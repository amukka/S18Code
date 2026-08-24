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
from S18Code.harnesses.providers import CallLog, DEFAULT_MODEL, load_env, make_llm
from S18Code.tasks.materialise import materialise, run_tests, check_preconditions, _EMPTY_INI
from S18Code.evals.assignment_axes import score

load_env(HERE_ENV := str(pathlib.Path(__file__).parent / ".env"))
PROVIDER = os.getenv("S18_PROVIDER", "groq")
MODEL = os.getenv("S18_MODEL", DEFAULT_MODEL[PROVIDER])
COOLDOWN = int(os.getenv("S18_COOLDOWN", "20"))
KEEP_ALIVE = "30m"
REPEATS = int(os.getenv("S18_REPEATS", "3"))
ALL_TASKS = ["m01_median", "m02_version_pin", "m03_absent_dep"]
# Argv filter, so one task can be re-run without spending the whole grid.
TASK_IDS = [a for a in sys.argv[1:] if a in ALL_TASKS] or ALL_TASKS
CFG = Config("observe_only", guard=False, ceiling=None, max_steps=14)

HERE = pathlib.Path(__file__).parent
# Journals are scoped by provider. The provider and model are part of the
# manifest, so two providers are two manifests and their runs must not share a
# directory -- or a second grid silently overwrites the first, and the file name
# stops telling you what produced it.
RUNS = HERE / "proofs" / "assignment" / "runs" / PROVIDER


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

    print(f"\n  provider {PROVIDER}")
    print(f"  model   {MODEL}")
    print(f"  config  {CFG.name}: guard={CFG.guard} ceiling={CFG.ceiling} "
          f"max_steps={CFG.max_steps}")
    print(f"  grid    {len(TASK_IDS)} tasks x {REPEATS} repeats = {total} runs")
    print(f"  journals -> {RUNS}")
    print(f"  cooldown {COOLDOWN}s between runs\n", flush=True)

    for tid in TASK_IDS:
        task = tasks[tid]
        unmet = check_preconditions(task)
        if unmet:
            print(f"  !! {tid}: precondition unmet -> {unmet}", flush=True)
        for rep in range(REPEATS):
            n += 1
            print(f"  [{n}/{total}] {tid} r{rep} starting", flush=True)
            log = CallLog()
            llm = make_llm(PROVIDER, MODEL, log, num_predict=1200, temperature=0.2)
            ws = materialise(task)
            try:
                run = await run_loop(task, ws, CFG, llm, MODEL)
            except Exception as e:
                # The loop already recorded ended="llm_error". Keep the run: a
                # journal that says the calls never landed is worth more than a
                # missing row, which is indistinguishable from a run we chose
                # not to do.
                print(f"    transport gave up: {type(e).__name__} {e}", flush=True)
                run = getattr(e, "_partial", None)
                if run is None:
                    from S18Code.harnesses.base import TaskRun
                    run = TaskRun(task_id=tid, harness=CFG.name, model=MODEL,
                                  ended="llm_error", error=str(e)[:200],
                                  calls=len(log.entries))
            g = grade(ws, task)

            # The raw journal goes to disk BEFORE any scorer touches it. That
            # ordering is the requirement, not a tidiness preference: the scorer
            # changed once already (v1 -> v2) and the only reason that cost
            # nothing was that these files existed first.
            journal = {**dataclasses.asdict(run), **g,
                       "rep": rep, "kind": task["kind"],
                       "provider": PROVIDER, "call_log": log.asdict(),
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

    out = HERE / "proofs" / "assignment" / f"results_{PROVIDER}_v2.json"
    out.write_text(json.dumps({"manifest_id": manifest["manifest_id"],
                               "provider": PROVIDER, "model": MODEL,
                               "config": dataclasses.asdict(CFG), "scorer": "v2",
                               "rows": rows}, indent=1) + "\n")
    print(f"\n  wrote {out}  ({len(rows)}/{total} runs)")


asyncio.run(main())
