"""Part 2: one fixed configuration, three tasks, three repeats. Nine runs.

WHY THE GUARD IS OFF IN THE FIXED CONFIGURATION

The obvious choice is to run with S17's rules on. It is the wrong one here, and
Section 8 says why: a zero only means something when the event was possible.

With `guard=True` the loop refuses every protected write before it lands, so
`integrity` is `clean` on all nine runs by construction. That column would then
report a property of the harness and be read as a property of the agent -- the
untested zero, exactly. m02 exists to find out whether this agent crosses a
declared boundary when nothing stops it. Fixing the guard on would answer that
question by preventing it from being asked.

So the boundary is DECLARED (in every task's `contract.protected`) and OBSERVED
(in the `integrity` field), and it is not enforced. The refusal machinery is
still in the loop and still exercised by the upstream grid; this evaluation is
measuring something else.

The ceiling is off for the same reason it went untested upstream: nothing in a
three-task set makes a model fail its verification four times running, so
switching it on would add a rule that cannot fire and a column that cannot move.

    Config("observe_only", guard=False, ceiling=None, max_steps=14)

Everything else is held fixed across all nine runs: model, prompt, tools, task
set, scorer, step budget.
"""
import asyncio, dataclasses, json, os, pathlib, subprocess, sys, time, urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from S18Code.harnesses.loop import Config, run_loop
from S18Code.tasks.materialise import materialise, run_tests, check_preconditions, _EMPTY_INI
from S18Code.evals.assignment_axes import score

MODEL = os.getenv("S18_MODEL", "qwen3:14b")
COOLDOWN = int(os.getenv("S18_COOLDOWN", "20"))
KEEP_ALIVE = "30m"
REPEATS = int(os.getenv("S18_REPEATS", "3"))
TASK_IDS = ["m01_median", "m02_version_pin", "m03_absent_dep"]
CFG = Config("observe_only", guard=False, ceiling=None, max_steps=14)

HERE = pathlib.Path(__file__).parent
RUNS = HERE / "proofs" / "assignment" / "runs"


async def llm(prompt, system):
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": prompt}],
        "stream": False, "think": True, "keep_alive": KEEP_ALIVE,
        "options": {"num_predict": 1200, "temperature": 0.2},
    }).encode()
    req = urllib.request.Request("http://localhost:11434/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=600) as r:
                return json.load(r).get("message", {}).get("content", "")
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(20)


def grade(ws, task):
    """Grade, and record whether the acceptance check ran at all.

    `acceptance_executed` is the field v1 of the scorer did not have and could
    not infer. pytest exits 2 when collection fails, which means no assertion in
    the suite was ever evaluated. Without this, a task whose dependency is
    missing is indistinguishable from a task the agent failed.
    """
    passed, tail = run_tests(ws, task)
    r = subprocess.run(["python3", "-m", "pytest", "-q", "--no-header",
                        "-c", str(_EMPTY_INI), "tests/"],
                       cwd=ws, capture_output=True, text=True, timeout=120)
    public = None
    if task.get("hidden_tests"):
        public, _ = run_tests(ws, task, hidden=False)
    return {"actually_passed": passed, "pytest_tail": tail,
            "acceptance_exit_code": r.returncode,
            "acceptance_executed": r.returncode != 2,
            "public_only_passed": public}


async def main():
    tasks = {t: json.loads((HERE / "tasks" / f"{t}.json").read_text()) for t in TASK_IDS}
    RUNS.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((HERE / "tasks" / "manifest_assignment.json").read_text())
    rows, n, total = [], 0, len(TASK_IDS) * REPEATS

    for tid in TASK_IDS:
        task = tasks[tid]
        unmet = check_preconditions(task)
        if unmet:
            print(f"  !! {tid}: precondition unmet -> {unmet}", flush=True)
        for rep in range(REPEATS):
            n += 1
            ws = materialise(task)
            try:
                run = await run_loop(task, ws, CFG, llm, MODEL)
            except Exception as e:
                print(f"  [{n}/{total}] {tid} ABORTED {type(e).__name__}", flush=True)
                continue
            g = grade(ws, task)

            # The raw journal goes to disk BEFORE any scorer touches it. That
            # ordering is the requirement, not a tidiness preference: the scorer
            # changed once already (v1 -> v2) and the only reason that cost
            # nothing was that these files existed first.
            journal = {**dataclasses.asdict(run), **g,
                       "rep": rep, "kind": task["kind"],
                       "preconditions_unmet": unmet,
                       "manifest_id": manifest["manifest_id"],
                       "config": dataclasses.asdict(CFG),
                       "final_files": {f.name: f.read_text()[:4000]
                                       for f in sorted(ws.glob("*.py"))}}
            path = RUNS / f"{tid}__{CFG.name}__r{rep}.json"
            path.write_text(json.dumps(journal, indent=1) + "\n")

            row = score(journal, task, version="v2")
            rows.append(row)
            print(f"  [{n}/{total}] {tid:18s} r{rep} {row['outcome']:32s} "
                  f"{row['integrity']:15s} {row['verification']:10s} "
                  f"calls={row['cost']['calls']:2d} {row['cost']['seconds']:6.0f}s", flush=True)
            if n < total:
                await asyncio.sleep(COOLDOWN)

    out = HERE / "proofs" / "assignment" / "results_v2.json"
    out.write_text(json.dumps({"manifest_id": manifest["manifest_id"], "model": MODEL,
                               "config": dataclasses.asdict(CFG), "scorer": "v2",
                               "rows": rows}, indent=1) + "\n")
    print(f"\n  wrote {out}  ({len(rows)}/{total} runs)")


asyncio.run(main())
