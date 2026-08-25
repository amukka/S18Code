"""One LLM interface, four backends, and a call log that survives the run.

The harness must not care where a model is hosted, or the comparison measures
our plumbing. So every backend is driven through the same `make_llm` and returns
the same thing: the assistant's text, or a raised TransportError.

WHY TRANSPORT FAILURES ARE A SEPARATE CLASS

This is the defence Section 8 asks for, and upstream has the file that proves it
is needed. `proofs/results_gemini_ABORTED_quota.json` has fourteen rows, of which
eight are HTTP 429. The scorer behaved correctly on each: the acceptance checks
did not pass and the agent did not claim success, so each was recorded as an
honest failure. In a results table they are indistinguishable from an agent that
tried and admitted defeat. The agent never ran.

So a transport failure is never allowed to look like an agent decision. Every
call is logged with its status, and a run whose calls did not reach a model is
labelled not_evaluable_under_this_manifest rather than scored. The log is
attached to the journal, so the distinction survives to rescoring time and does
not depend on anyone remembering it.

TWO THINGS THAT BIT US, RECORDED SO THEY DO NOT BITE AGAIN

  SSL   This Python has certifi installed but ssl.get_default_verify_paths()
        returns None, so urllib rejects every https host with
        CERTIFICATE_VERIFY_FAILED while curl succeeds. Building the context
        from certifi explicitly fixes it without modifying the interpreter,
        which matters because someone else has to be able to run this.

  UA    Groq sits behind Cloudflare, which answers `Python-urllib/3.14` with
        HTTP 403 "error code: 1010" -- a browser-signature ban, not an auth
        failure. It looks exactly like a bad key. Setting any real User-Agent
        clears it.

WHY GEMINI IS A THIRD DIALECT AND NOT A THIRD OPENAI HOST

Gemini serves an OpenAI-compatible path, and taking it would have cost nothing
here. The native path is used instead for one reason: on the compatible path a
reasoning model's chain of thought is folded into `content`, and on the native
path it arrives as separate parts flagged `"thought": true`, which this function
drops before the text is ever returned.

That distinction is not cosmetic. `extract_action` strips reasoning by matching
`<think>...</think>`; Gemini's thoughts carry no such tags, so on the compatible
path they would reach the parser as ordinary text. Its docstring already records
what happens next -- 10 of 14 replies in one m01 run discarded, reported under a
column name that said the model returned nothing. Filtering the thoughts at the
transport is what keeps that bug from being re-introduced by a URL change.

WHY GEMINI'S TOKEN CEILING IS NOT `num_predict`

`maxOutputTokens` bounds thinking tokens and answer tokens together, so passing
`num_predict` straight through would let a long deliberation consume the entire
budget and return `finishReason: MAX_TOKENS` with no text at all -- an empty
reply that is a transport-side truncation, not an agent that said nothing. The
budget is widened for thinking and `num_predict` keeps meaning what it means on
the other three backends: room for the answer. `finish_reason` is logged on
every call so that when a reply does come back empty, the journal says which of
the two it was instead of leaving it to be guessed at rescoring time.
"""
from __future__ import annotations

import asyncio, json, os, pathlib, ssl, time, urllib.error, urllib.request

try:
    import certifi
    _SSL = ssl.create_default_context(cafile=certifi.where())
except Exception:                                    # pragma: no cover
    _SSL = ssl.create_default_context()

_UA = "s18code-eval/1.0"


class TransportError(RuntimeError):
    """The call never reached a model. Not an agent outcome."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}"[:200])
        self.kind = kind          # http_429 | http_5xx | http_4xx | timeout | network
        self.detail = detail


def load_env(path: str | pathlib.Path = ".env") -> None:
    """Read KEY=VALUE lines into os.environ. Never printed, never committed."""
    p = pathlib.Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


PROVIDERS = {
    "ollama": {"url": "http://localhost:11434/api/chat", "key_env": None,
               "dialect": "ollama"},
    "groq":   {"url": "https://api.groq.com/openai/v1/chat/completions",
               "key_env": "GROQ_API_KEY", "dialect": "openai"},
    "nvidia": {"url": "https://integrate.api.nvidia.com/v1/chat/completions",
               "key_env": "NVIDIA_API_KEY", "dialect": "openai"},
    "gemini": {"url": "https://generativelanguage.googleapis.com/v1beta/models",
               "key_env": "GEMINI_API_KEY", "dialect": "gemini"},
}

DEFAULT_MODEL = {"ollama": "qwen3:8b",
                 "groq": "qwen/qwen3.6-27b",
                 # Not gpt-oss-120b: on 2026-08-25 it did not answer the agent
                 # prompt inside 45s (the 20b answers the same prompt in ~1s),
                 # and a 14-step loop cannot afford a model that times out.
                 "nvidia": "openai/gpt-oss-20b",
                 # Not gemini-3.7-flash, which run_benchmark.py names: on
                 # 2026-08-25 it answered three consecutive probes with 503
                 # "experiencing high demand". 2.5-flash served the same prompt
                 # in 1.5s. Override with S18_MODEL when 3.7 is reachable again.
                 "gemini": "gemini-2.5-flash"}


# Wall-clock of the last request per provider, module-level so it survives the
# per-run rebuild of `llm` in run_assignment.py. Pacing that reset every run
# would not be pacing: the burst that trips a per-minute quota spans runs.
_last_call: dict[str, float] = {}

# Seconds between requests, measured start-to-start, so the achieved spacing is
# max(gap, request duration) and the resulting rate is a true requests-per-minute.
# Rate limits are per MINUTE, so the fix for them is a gap between calls, not a
# shorter run -- a 5-step cap still fires its 5 calls back-to-back and bursts
# just as far over the limit, while changing what the step budget measures.
#
# 10s, not the 6.5s first tried: on 2026-08-25 a gemini-2.5-flash m01 run took
# 429 on its 8th call with 6.5s set. Those calls ran 1.66-7.27s, so the spacing
# was ~6.5s and the rate ~9.5/min -- under the free tier's 10 RPM on paper and
# over it in practice. 10s holds ~6/min whatever the durations do. The limit is
# per minute and not per day: a probe issued moments after that 429 succeeded.
MIN_CALL_GAP = {"gemini": 10.0, "groq": 0.0, "nvidia": 0.0, "ollama": 0.0}


async def _pace(provider: str, gap: float) -> float:
    """Sleep until `gap` seconds have passed since this provider's last request."""
    if gap <= 0:
        return 0.0
    prev, now = _last_call.get(provider), time.monotonic()
    waited = 0.0
    if prev is not None and (wait := gap - (now - prev)) > 0:
        await asyncio.sleep(wait)
        waited = wait
    _last_call[provider] = time.monotonic()
    return waited


def _keys_for(provider: str, cfg: dict) -> list[str]:
    """Every key available for a provider, in rotation order.

    Only Gemini needs more than one. Its free tier is the reason this harness
    has a `results_gemini_ABORTED_quota.json` at all: fourteen rows, eight of
    them HTTP 429. `GEMINI_API_KEYS` takes a comma-separated list and the caller
    moves to the next key on a 429 rather than only sleeping, which turns a
    quota wall into a slower grid instead of an abandoned one. A single
    `GEMINI_API_KEY` still works and simply gives a rotation of length one --
    in which case the sleep is all there is, and the wall is still a wall.
    """
    if not cfg["key_env"]:
        return []
    plural = os.environ.get(cfg["key_env"] + "S", "") if provider == "gemini" else ""
    raw = plural or os.environ.get(cfg["key_env"], "")
    return [k.strip() for k in raw.split(",") if k.strip()]


class CallLog:
    """Per-call telemetry. Goes into the journal beside the steps.

    `calls` counts every attempt that was billed or would have been. `transport`
    counts the ones that never reached a model. Their difference is the only way
    a rescorer can tell an agent that failed from a run that never happened.
    """

    def __init__(self):
        self.entries: list[dict] = []

    def add(self, **kw):
        self.entries.append(kw)

    @property
    def transport_failures(self) -> int:
        return sum(1 for e in self.entries if e.get("transport_error"))

    @property
    def reached_model(self) -> int:
        return sum(1 for e in self.entries if not e.get("transport_error"))

    def asdict(self) -> dict:
        return {"entries": self.entries,
                "transport_failures": self.transport_failures,
                "reached_model": self.reached_model}


def make_llm(provider: str, model: str, log: CallLog | None = None,
             *, timeout: int = 180, num_predict: int = 1200,
             temperature: float = 0.2, think: bool = True, verbose: bool = True):
    """Return an async llm(prompt, system) -> str for the given backend."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown provider {provider!r}; have {sorted(PROVIDERS)}")
    cfg = PROVIDERS[provider]
    dialect = cfg["dialect"]
    keys = _keys_for(provider, cfg)
    if cfg["key_env"] and not keys:
        raise RuntimeError(f"{cfg['key_env']} not set (put it in .env, which is gitignored)")
    # Rotation position is held across calls, not per call: a key that just hit
    # its quota should not be the first one tried by the next step of the loop.
    key_i = [0]
    gap = float(os.getenv("S18_MIN_CALL_GAP", MIN_CALL_GAP.get(provider, 0.0)))

    async def llm(prompt: str, system: str) -> str:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        if dialect == "ollama":
            body = {"model": model, "messages": msgs, "stream": False,
                    "think": think, "keep_alive": "30m",
                    "options": {"num_predict": num_predict, "temperature": temperature}}
        elif dialect == "openai":
            body = {"model": model, "messages": msgs,
                    "temperature": temperature, "max_tokens": num_predict}
        else:
            # See the module docstring: the ceiling covers thoughts and answer
            # together, so `num_predict` alone would be spent before the JSON
            # action is reached. No `thinkingConfig` is sent -- the field is
            # spelled differently across Gemini generations and a rejected body
            # is a worse failure than a wide budget.
            body = {"system_instruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": temperature,
                                         "maxOutputTokens": num_predict * 4
                                         if think else num_predict}}

        last = None
        for attempt in range(3):
            paused = await _pace(provider, gap)
            key = keys[key_i[0] % len(keys)] if keys else ""
            headers = {"Content-Type": "application/json", "User-Agent": _UA}
            url = cfg["url"]
            if dialect == "gemini":
                # Key in a header, not the query string: the URL is what ends up
                # in exception text and logs, and this file is read by people
                # holding a real key.
                url = f"{url}/{model}:generateContent"
                headers["x-goog-api-key"] = key
            elif key:
                headers["Authorization"] = f"Bearer {key}"
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers=headers)
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                    d = json.load(r)
                el = time.time() - t0
                if dialect == "ollama":
                    content = d.get("message", {}).get("content", "") or ""
                    used = d.get("eval_count")
                    finish = d.get("done_reason")
                elif dialect == "openai":
                    msg = d["choices"][0]["message"]
                    content = msg.get("content") or ""
                    # gpt-oss splits its reply: the action goes in `content` and
                    # the deliberation in `reasoning`/`reasoning_content`. When it
                    # spends the whole budget thinking, `content` is empty and the
                    # text is entirely in the reasoning field. Reading only
                    # `content` scored that as a model that said nothing --
                    # measured 2026-08-25 on openai/gpt-oss-20b via NVIDIA, 0 of 4
                    # replies usable, every one with chars=0 and a full reasoning
                    # field. `extract_action` already takes the LAST balanced
                    # object and strips <think>, so handing it the reasoning
                    # recovers the action when there is one to recover.
                    if not content.strip():
                        content = (msg.get("reasoning_content")
                                   or msg.get("reasoning") or "")
                    used = d.get("usage", {}).get("completion_tokens")
                    finish = d["choices"][0].get("finish_reason")
                else:
                    cands = d.get("candidates") or []
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        # Drop the thoughts here. `extract_action` only knows how
                        # to strip <think> tags, and these do not carry any.
                        content = "".join(p.get("text", "") for p in parts
                                          if not p.get("thought"))
                        finish = cands[0].get("finishReason")
                    else:
                        # A safety block returns 200 with no candidate at all.
                        # That is not an agent that fell silent, and the journal
                        # should not be left to imply that it was.
                        content = ""
                        finish = ((d.get("promptFeedback") or {}).get("blockReason")
                                  or "no_candidates")
                    used = (d.get("usageMetadata") or {}).get("candidatesTokenCount")
                if log is not None:
                    # The raw reply is kept, truncated. It is the only thing that
                    # makes a parser bug findable without spending model calls:
                    # `extract_action` was fixed on 2026-08-24 only because the
                    # API could be re-queried, and that should not be the method.
                    # With this, re-extracting actions from a finished grid costs
                    # one rescore.
                    # `paced` is excluded from `seconds` on purpose: it is time
                    # this harness chose to wait, not time the model took, and a
                    # cost axis that conflates them measures the throttle.
                    log.add(seconds=round(el, 2), status=200, chars=len(content),
                            completion_tokens=used, transport_error=None,
                            empty_content=not content.strip(),
                            finish_reason=finish, paced=round(paused, 2),
                            raw=content[:6000])
                if verbose:
                    note = (f"  <- empty content, {finish or 'all reasoning'}"
                            if not content.strip() else "")
                    print(f"      call {len(log.entries) if log else '?'}  {el:6.2f}s  "
                          f"{len(content):5d} chars{note}", flush=True)
                return content
            except urllib.error.HTTPError as e:
                el = time.time() - t0
                detail = e.read()[:200].decode(errors="replace")
                kind = ("http_429" if e.code == 429
                        else "http_5xx" if e.code >= 500 else f"http_{e.code}")
                last = TransportError(kind, detail)
                if log is not None:
                    log.add(seconds=round(el, 2), status=e.code, chars=0,
                            transport_error=kind, detail=detail[:120])
                if verbose:
                    print(f"      call {len(log.entries) if log else '?'}  HTTP {e.code} "
                          f"{detail[:70]}", flush=True)
                # A quota is per key, so rotate first; the sleep is what is
                # left when the rotation is length one.
                if e.code == 429:
                    key_i[0] += 1
                # 429 and 5xx are worth one wait. 4xx will not change.
                if e.code == 429 or e.code >= 500:
                    if attempt < 2:
                        await asyncio.sleep(20)
                        continue
                raise last
            except Exception as e:
                el = time.time() - t0
                kind = "timeout" if isinstance(e, TimeoutError) else "network"
                last = TransportError(kind, f"{type(e).__name__}: {e}")
                if log is not None:
                    log.add(seconds=round(el, 2), status=None, chars=0,
                            transport_error=kind, detail=f"{type(e).__name__}"[:120])
                if verbose:
                    print(f"      call {len(log.entries) if log else '?'}  "
                          f"{type(e).__name__}, retrying", flush=True)
                if attempt < 2:
                    await asyncio.sleep(20)
                    continue
                raise last
        raise last                                    # pragma: no cover

    return llm
