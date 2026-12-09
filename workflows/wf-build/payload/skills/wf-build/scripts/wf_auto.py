#!/usr/bin/env python3
"""Auto mode telemetry: counts of denials and memory reruns per run. Counts only; never commands, paths or content.

    wf_auto.py report      print the current run's counts as one JSON line

Kept in auto-telemetry.json in the project's wf-build state folder, for the last 20 runs. Standard library only.
"""
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wf_build  # noqa: E402

PATH = os.path.join(wf_build.ROOT, "auto-telemetry.json")
KEEP_RUNS = 20


def current_run():
    try:
        run = json.loads(wf_build._read(wf_build.CUR))["task_id"]
        return run if isinstance(run, str) and run else "none"
    except Exception:
        return "none"


def load():
    """Every well-formed run on file, oldest first. A damaged file counts as empty."""
    try:
        runs = json.loads(wf_build._read(PATH))["runs"]
        return [r for r in runs if isinstance(r, dict) and isinstance(r.get("run"), str) and all(
            isinstance(r.get(k), dict) and all(type(n) is int for n in r[k].values()) for k in ("denials", "memory"))]
    except Exception:
        return []


def record(group, kind):
    """Add one to a count: group is 'denials' or 'memory'. Telemetry never breaks its caller."""
    try:
        with wf_build.file_lock(PATH, timeout=2):
            runs, run = load(), current_run()
            mine = next((r for r in runs if r["run"] == run), None) or {"run": run, "denials": {}, "memory": {}}
            mine[group][kind] = mine[group].get(kind, 0) + 1
            runs = [r for r in runs if r["run"] != run] + [mine]
            wf_build.atomic_write_json(PATH, {"schema_version": 1, "privacy": "counts only", "runs": runs[-KEEP_RUNS:]})
    except (Exception, SystemExit):
        pass


def report():
    run = current_run()
    return next((r for r in load() if r["run"] == run), {"run": run, "denials": {}, "memory": {}})


if __name__ == "__main__":
    if sys.argv[1:] != ["report"]:
        sys.exit(__doc__)
    print(json.dumps(report()))
