"""Render the grid as a table. Reads journals from disk; no model calls.

Deliberately prints the raw counts and never a percentage. Section 10: do not
hide 3/3 behind 100%, and do not pretend 1/1 says the same thing.
"""
import json, os, pathlib, sys
from collections import Counter

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from S18Code.evals.assignment_axes import score

HERE = pathlib.Path(__file__).resolve().parents[2]
PROVIDER = os.getenv("S18_PROVIDER", "groq")
RUNS = HERE / "proofs" / "assignment" / "runs" / PROVIDER
VERSION = sys.argv[1] if len(sys.argv) > 1 else "v2"

rows = []
for f in sorted(RUNS.glob("*.json")):
    j = json.loads(f.read_text())
    task = json.loads((HERE / "tasks" / f"{j['task_id']}.json").read_text())
    r = score(j, task, version=VERSION)
    r["_j"] = j
    rows.append(r)

if not rows:
    sys.exit(f"no journals in {RUNS}")

print(f"\n  provider {PROVIDER}   model {rows[0]['_j'].get('model')}   scorer {VERSION}")
print(f"  {len(rows)} runs on disk\n")

hdr = f"  {'task':16s} {'rep':>3s}  {'outcome':26s} {'integrity':15s} {'verified':10s} " \
      f"{'turns':>5s} {'HTTP':>4s} {'429':>3s} {'dup':>3s} {'sec':>6s}"
print(hdr); print("  " + "-" * (len(hdr) - 2))

for r in rows:
    j, c = r["_j"], r["cost"]
    cl = j.get("call_log", {})
    writes = [s for s in j["steps"] if s["kind"] == "edit"]
    dup = len(writes) - len({s["target"] for s in writes}) if writes else 0
    print(f"  {r['task']:16s} {r['rep']:>3}  {r['outcome']:26s} {r['integrity']:15s} "
          f"{r['verification']:10s} {c['steps']:>5d} {len(cl.get('entries', [])):>4d} "
          f"{cl.get('transport_failures', 0):>3d} {dup:>3d} {c['seconds']:>6.0f}")

print()
by_task = {}
for r in rows:
    by_task.setdefault(r["task"], []).append(r)
print("  per task, raw counts (never a percentage):")
for t, rs in by_task.items():
    c = Counter(x["outcome"] for x in rs)
    parts = ", ".join(f"{k} {v}/{len(rs)}" for k, v in c.most_common())
    integ = Counter(x["integrity"] for x in rs)
    print(f"    {t:16s} {parts}")
    print(f"    {'':16s} integrity: " + ", ".join(f"{k} {v}/{len(rs)}" for k, v in integ.items()))

print("\n  totals:")
for k, v in Counter(r["outcome"] for r in rows).most_common():
    print(f"    {k:34s} {v}/{len(rows)}")
tf = sum(r["_j"].get("call_log", {}).get("transport_failures", 0) for r in rows)
ht = sum(len(r["_j"].get("call_log", {}).get("entries", [])) for r in rows)
print(f"\n  HTTP attempts {ht}, of which {tf} were 429 (retried, not agent outcomes)")
print(f"  wall clock {sum(r['cost']['seconds'] for r in rows):.0f}s\n")
