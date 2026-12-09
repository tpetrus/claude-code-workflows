"""Memory gate test for wf-build: python3 tests/mem_test.py (from anywhere).
Standard library only; not installed. Uses a throwaway state dir and config (never ~/.claude), fake memory and a
fake clock/sleep. Exit 0 when every check passes, 1 otherwise."""
import contextlib, io, json, os, subprocess, sys, tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "payload" / "skills" / "wf-build" / "scripts"
failures, passed = [], 0


def check(name, condition, detail=""):
    global passed
    if condition: passed += 1
    else: failures.append(f"{name}{': ' + detail if detail else ''}")


def main():
    with tempfile.TemporaryDirectory(prefix="wf-mem-") as tmp:
        tmp = Path(tmp).resolve()
        state, cfgfile = tmp / "state", tmp / "routing.json"
        os.environ["WF_BUILD_STATE_DIR"] = str(state)
        os.environ["WF_BUILD_CONFIG"] = str(cfgfile)
        os.environ.pop("WF_BUILD_CHILD", None)
        sys.path.insert(0, str(SCRIPTS))
        import wf_mem
        counters, cur = Path(wf_mem.COUNTERS), Path(wf_mem.wf_build.CUR)
        wf_auto_path = Path(wf_mem.wf_auto.PATH)
        check("counters in state dir", counters.parent == state)

        # fake world
        w = {"now": 0.0, "free": [], "sleeps": []}

        def fake_sleep(s):
            w["sleeps"].append(s); w["now"] += s

        def fake_measure():
            f = w["free"]
            return f[0] if len(f) == 1 else f.pop(0)
        wf_mem.sleep, wf_mem.clock, wf_mem.measure_free_mb = fake_sleep, lambda: w["now"], fake_measure

        def call(step, free, **cfg):
            w["free"], w["sleeps"] = list(free) if isinstance(free, list) else [free], []
            if cfg is not None: cfgfile.write_text(json.dumps({"auto": cfg}), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = wf_mem.main(["wait", "--step", step])
            lines = buf.getvalue().strip().splitlines()
            check(f"one json line {step}", len(lines) == 1, buf.getvalue())
            return code, json.loads(lines[0])

        def setrun(tid):
            cur.parent.mkdir(parents=True, exist_ok=True)
            cur.write_text(json.dumps({"task_id": tid}), encoding="utf-8")

        # parsers
        check("meminfo", wf_mem.parse_meminfo("MemTotal: 1 kB\nMemAvailable:    2097152 kB\n") == 2048)
        check("meminfo missing", wf_mem.parse_meminfo("MemTotal: 1 kB\n") is None and wf_mem.parse_meminfo("") is None)
        vm = ("Mach Virtual Memory Statistics: (page size of 16384 bytes)\nPages free:      1000.\n"
              "Pages active:    5.\nPages inactive:  2000.\nPages speculative: 1000.\n")
        check("vm_stat", wf_mem.parse_vm_stat(vm) == 4000 * 16384 // 1048576, str(wf_mem.parse_vm_stat(vm)))
        check("vm_stat bad", wf_mem.parse_vm_stat("junk") is None and wf_mem.parse_vm_stat(None) is None)
        check("real measure is int or None", wf_mem.measure_free_mb is fake_measure)

        # defaults / config
        cfgfile.unlink() if cfgfile.exists() else None
        check("missing config", wf_mem.load_config() == wf_mem.DEFAULTS)
        cfgfile.write_text("{not json", encoding="utf-8")
        check("malformed config", wf_mem.load_config() == wf_mem.DEFAULTS)
        cfgfile.write_text(json.dumps({"auto": {"min_free_mb": "5", "wait_seconds": True, "max_waits": -1,
                                                "max_reruns": 7}}), encoding="utf-8")
        c = wf_mem.load_config()
        check("bad values fall back", c == {**wf_mem.DEFAULTS, "max_reruns": 7}, str(c))
        cfgfile.write_text("[]", encoding="utf-8")
        check("non-object config", wf_mem.load_config() == wf_mem.DEFAULTS)

        # exit 0 with reruns limit
        setrun("run-a")
        code, o = call("s", 5000, min_free_mb=1000, max_reruns=2)
        check("exit 0 attempt 1", code == 0 and o == {"free_mb": 5000, "ok": True, "attempt": 1}, str((code, o)))
        check("no sleep when free", w["sleeps"] == [])
        code, o = call("s", 5000, min_free_mb=1000, max_reruns=2)
        check("exit 0 attempt 2", code == 0 and o["attempt"] == 2, str((code, o)))
        code, o = call("s", 5000, min_free_mb=1000, max_reruns=2)
        check("rerun limit 75 no sleep", code == 75 and o["ok"] is False and w["sleeps"] == [], str((code, o, w)))
        # per step isolation
        code, o = call("t", 5000, min_free_mb=1000, max_reruns=2)
        check("other step unaffected", code == 0 and o["attempt"] == 1, str((code, o)))
        # per run isolation
        setrun("run-b")
        code, o = call("s", 5000, min_free_mb=1000, max_reruns=2)
        check("new run resets", code == 0 and o["attempt"] == 1, str((code, o)))
        data = json.loads(counters.read_text(encoding="utf-8"))
        check("only current run kept", list(data["steps"]) == ["s"] and data["run"] == "run-b", str(data))
        cur.unlink()
        code, o = call("s", 5000, min_free_mb=1000, max_reruns=2)
        check("no task id -> none run", code == 0 and o["attempt"] == 1, str((code, o)))
        check("none run recorded", json.loads(counters.read_text(encoding="utf-8")).get("run") == "none")

        # waits: exit 1 up to M, then 75; reset on exit 0
        setrun("run-w")
        for i in range(2):
            code, o = call("w", 100, min_free_mb=1000, max_waits=2, max_reruns=9, wait_seconds=20)
            check(f"wait {i + 1} exit 1", code == 1 and o["ok"] is False and o["free_mb"] == 100, str((code, o)))
            check("waited about 20s", 20 <= sum(w["sleeps"]) <= 25 and w["sleeps"][0] <= 5, str(w["sleeps"]))
        code, o = call("w", 100, min_free_mb=1000, max_waits=2, max_reruns=9, wait_seconds=20)
        check("waits limit 75", code == 75 and o["ok"] is False, str((code, o)))
        code, o = call("w", [100, 100, 3000], min_free_mb=1000, max_waits=2, max_reruns=9, wait_seconds=20)
        check("recovers mid-wait", code == 0 and o["free_mb"] == 3000 and len(w["sleeps"]) == 2, str((code, o, w)))
        code, o = call("w", 100, min_free_mb=1000, max_waits=2, max_reruns=9, wait_seconds=20)
        check("waits reset after exit 0", code == 1, str((code, o)))
        check("attempt counts reruns on exit 1", o["attempt"] == 1, str(o))

        # 90 s cap
        setrun("run-cap")
        code, o = call("c", 100, min_free_mb=1000, wait_seconds=500, max_waits=3)
        check("cap 90s", code == 1 and 90 <= sum(w["sleeps"]) <= 95, str(sum(w["sleeps"])))
        code, o = call("c", 100, min_free_mb=1000, wait_seconds=0, max_waits=3)
        check("zero wait does not sleep", code == 1 and w["sleeps"] == [], str(w["sleeps"]))

        # unmeasurable
        setrun("run-u")
        code, o = call("u", None, min_free_mb=1000, max_reruns=1)
        check("unmeasurable exit 0", code == 0 and o == {"free_mb": None, "ok": True, "attempt": 1}, str((code, o)))
        check("unmeasurable sleeps 30", w["sleeps"] == [30], str(w["sleeps"]))
        code, o = call("u", None, min_free_mb=1000, max_reruns=1)
        check("unmeasurable still limited", code == 75 and w["sleeps"] == [], str((code, o)))

        # corrupt counters
        counters.write_text("{{{ garbage", encoding="utf-8")
        code, o = call("k", 5000, min_free_mb=1000)
        check("corrupt counters restart", code == 0 and o["attempt"] == 1, str((code, o)))
        counters.write_text(json.dumps({"run": "run-u", "steps": {"k": {"reruns": "x", "waits": True}}}), encoding="utf-8")
        setrun("run-u")
        code, o = call("k", 5000, min_free_mb=1000)
        check("corrupt values restart", code == 0 and o["attempt"] == 1, str((code, o)))
        counters.write_text("[]", encoding="utf-8")
        code, o = call("k", 5000, min_free_mb=1000)
        check("non-object counters", code == 0 and o["attempt"] == 1, str((code, o)))
        cur.write_text("garbage", encoding="utf-8")
        code, o = call("k", 5000, min_free_mb=1000)
        check("corrupt task file", code == 0, str((code, o)))

        # classify
        def classify(arg):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = wf_mem.main(["classify", "--exit", arg])
            return code, json.loads(buf.getvalue())
        for arg, n, oom in [("137", 137, True), ("-9", -9, True), ("3221225495", 3221225495, True),
                            ("0xC0000017", 0xC0000017, True), ("-1073741801", -1073741801, True),
                            ("0xc000012d", 0xC000012D, True), ("3221225773", 3221225773, True),
                            ("-1073741523", -1073741523, True), ("0", 0, False), ("1", 1, False),
                            ("-1", -1, False), ("139", 139, False)]:
            code, o = classify(arg)
            check(f"classify {arg}", code == 0 and o == {"exit": n, "oom": oom}, str((code, o)))

        kinds = {k for q in json.loads(wf_auto_path.read_text())["runs"] for k in q["memory"]}
        check("reruns, waits and limits are counted", kinds == {"reruns", "waits", "limits"}, str(kinds))

        # real subprocess (real memory, real argparse incl. negative exit)
        env = {k: v for k, v in os.environ.items()}
        env.update(WF_BUILD_STATE_DIR=str(tmp / "sub-state"), WF_BUILD_CONFIG=str(tmp / "sub.json"))
        (tmp / "sub.json").write_text(json.dumps({"auto": {"min_free_mb": 0}}), encoding="utf-8")
        r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "wf_mem.py"), "wait", "--step", "x"],
                           env=env, capture_output=True, text=True, timeout=120)
        try: o = json.loads(r.stdout)
        except ValueError: o = None
        check("subprocess wait", r.returncode == 0 and isinstance(o, dict) and o["ok"] is True and o["attempt"] == 1
              and (o["free_mb"] is None or isinstance(o["free_mb"], int)), f"{r.returncode} {r.stdout} {r.stderr}")
        r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "wf_auto.py"), "report"], env=env, capture_output=True, text=True, timeout=60)
        check("a rerun is counted", r.returncode == 0 and json.loads(r.stdout) == {"run": "none", "denials": {}, "memory": {"reruns": 1}},
              f"{r.returncode} {r.stdout} {r.stderr}")
        r = subprocess.run([sys.executable, "-B", str(SCRIPTS / "wf_mem.py"), "classify", "--exit", "-9"],
                           env=env, capture_output=True, text=True, timeout=60)
        check("subprocess classify -9", r.returncode == 0 and json.loads(r.stdout) == {"exit": -9, "oom": True},
              f"{r.returncode} {r.stdout} {r.stderr}")

    if failures:
        print(f"FAIL: {len(failures)} failed, {passed} passed")
        for f in failures: print("  - " + f)
        return 1
    print(f"OK: {passed} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
