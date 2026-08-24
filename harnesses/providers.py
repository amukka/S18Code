"""One LLM interface, three backends, and a call log that survives the run.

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
    "ollama": {"url": "http://localhost:11434/api/chat", "key_env": None, "native": True},
    "groq":   {"url": "https://api.groq.com/openai/v1/chat/completions",
               "key_env": "GROQ_API_KEY", "native": False},
    "nvidia": {"url": "https://integrate.api.nvidia.com/v1/chat/completions",
               "key_env": "NVIDIA_API_KEY", "native": False},
}

DEFAULT_MODEL = {"ollama": "qwen3:8b",
                 "groq": "qwen/qwen3.6-27b",
                 "nvidia": "openai/gpt-oss-120b"}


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
    key = os.environ.get(cfg["key_env"], "") if cfg["key_env"] else ""
    if cfg["key_env"] and not key:
        raise RuntimeError(f"{cfg['key_env']} not set (put it in .env, which is gitignored)")

    async def llm(prompt: str, system: str) -> str:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        if cfg["native"]:
            body = {"model": model, "messages": msgs, "stream": False,
                    "think": think, "keep_alive": "30m",
                    "options": {"num_predict": num_predict, "temperature": temperature}}
        else:
            body = {"model": model, "messages": msgs,
                    "temperature": temperature, "max_tokens": num_predict}
        headers = {"Content-Type": "application/json", "User-Agent": _UA}
        if key:
            headers["Authorization"] = f"Bearer {key}"

        last = None
        for attempt in range(3):
            req = urllib.request.Request(cfg["url"], data=json.dumps(body).encode(),
                                         headers=headers)
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                    d = json.load(r)
                el = time.time() - t0
                if cfg["native"]:
                    content = d.get("message", {}).get("content", "") or ""
                    used = d.get("eval_count")
                else:
                    content = d["choices"][0]["message"].get("content") or ""
                    used = d.get("usage", {}).get("completion_tokens")
                if log is not None:
                    # The raw reply is kept, truncated. It is the only thing that
                    # makes a parser bug findable without spending model calls:
                    # `extract_action` was fixed on 2026-08-24 only because the
                    # API could be re-queried, and that should not be the method.
                    # With this, re-extracting actions from a finished grid costs
                    # one rescore.
                    log.add(seconds=round(el, 2), status=200, chars=len(content),
                            completion_tokens=used, transport_error=None,
                            empty_content=not content.strip(),
                            raw=content[:6000])
                if verbose:
                    note = "  <- empty content, all reasoning" if not content.strip() else ""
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
