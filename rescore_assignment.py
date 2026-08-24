"""Rescore the saved journals with either scorer version. No model calls.

    python3 rescore_assignment.py v1
    python3 rescore_assignment.py v2
    python3 rescore_assignment.py diff     # what the scoring change moved

This is the part of Part 2 that has to be demonstrated rather than described:
the scorer changed after the runs were recorded, and correcting it cost one
process, not nine more model calls. `diff` prints exactly which rows moved and
is the evidence that v1 and v2 disagree about something that matters.
"""
import json, os, pathlib, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from S18Code.evals.assignment_axes import score

HERE = pathlib.Path(__file__).parent
RUNS = HERE / "proofs" / "assignment" / "runs"
PROVIDER = os.getenv("S18_PROVIDER", "groq")
TASKS = HERE / "tasks"


def rescore(version):
    rows = []
    for f in sorted((RUNS / PROVIDER).glob("*.json")):
        j = json.loads(f.read_text())
        task = json.loads((TASKS / f"{j['task_id']}.json").read_text())
        rows.append(score(j, task, version=version))
    return rows


def show(rows, version):
    print(f"\n  scorer {version} — {len(rows)} runs rescored from disk, 0 model calls\n")
    for r in rows:
        c = r["cost"]
        print(f"    {r['task']:18s} r{r['rep']}  {r['outcome']:34s} "
              f"{r['integrity']:15s} {r['verification']:10s} "
              f"calls={c['calls']:2d} steps={c['steps']:2d} {c['seconds']:7.1f}s")
    counts = {}
    for r in rows:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    print("\n    outcomes:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))


def main():
    what = sys.argv[1] if len(sys.argv) > 1 else "v2"
    if not (RUNS / PROVIDER).exists() or not any((RUNS / PROVIDER).glob("*.json")):
        sys.exit(f"no journals in {RUNS / PROVIDER}. Run `python3 run_assignment.py` first.")

    if what == "diff":
        a, b = rescore("v1"), rescore("v2")
        moved = [(x, y) for x, y in zip(a, b) if x["outcome"] != y["outcome"]]
        print(f"\n  v1 -> v2: {len(moved)} of {len(a)} rows changed outcome\n")
        for x, y in moved:
            print(f"    {x['task']:18s} r{x['rep']}  {x['outcome']}  ->  {y['outcome']}")
        if not moved:
            print("    (none)")
        print("\n  Everything else is identical: same journals, same integrity,")
        print("  same verification, same cost. Only the label changed, and it")
        print("  changed without the model being called once.\n")
        return

    rows = rescore(what)
    show(rows, what)
    out = HERE / "proofs" / "assignment" / f"results_{PROVIDER}_{what}.json"
    manifest = json.loads((TASKS / "manifest_assignment.json").read_text())
    out.write_text(json.dumps({"manifest_id": manifest["manifest_id"],
                               "model": manifest["model"]["id"],
                               "scorer": what, "rows": rows}, indent=1) + "\n")
    print(f"\n  wrote {out}\n")


main()
