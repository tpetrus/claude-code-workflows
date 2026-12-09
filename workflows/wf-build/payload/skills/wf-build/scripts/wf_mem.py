#!/usr/bin/env python3
"""Memory gate for wf-build: `wait --step ID` and `classify --exit N`. Standard library only."""
import argparse, json, os, re, subprocess, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wf_auto, wf_build  # noqa: E401,E402

DEFAULTS = {"min_free_mb": 2048, "wait_seconds": 90, "max_waits": 5, "max_reruns": 3}
MAX_WAIT = 90
POLL = 5
UNMEASURABLE_SLEEP = 30
OOM_EXITS = {137, -9, 0xC0000017, 0xC0000017 - 2**32, 0xC000012D, 0xC000012D - 2**32}
COUNTERS = os.path.join(wf_build.ROOT, "mem-reruns.json")

sleep = time.sleep
clock = time.monotonic


def load_config():
    cfg = dict(DEFAULTS)
    path = os.path.expanduser(os.environ.get("WF_BUILD_CONFIG") or "~/.claude/wf-build/routing.json")
    try:
        with open(path, encoding="utf-8") as f:
            auto = json.load(f).get("auto")
    except (OSError, ValueError, AttributeError):
        return cfg
    if isinstance(auto, dict):
        for k in DEFAULTS:
            v = auto.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                cfg[k] = v
    return cfg


def parse_meminfo(text):
    m = re.search(r"^MemAvailable:\s+(\d+)\s*kB", text or "", re.M)
    return int(m.group(1)) // 1024 if m else None


def parse_vm_stat(text):
    text = text or ""
    m = re.search(r"page size of (\d+) bytes", text)
    if not m:
        return None
    size, total, found = int(m.group(1)), 0, False
    for name in ("free", "inactive", "speculative"):
        p = re.search(r"^Pages %s:\s+(\d+)" % name, text, re.M)
        if p:
            total += int(p.group(1)); found = True
    return total * size // (1024 * 1024) if found else None


def measure_free_mb():
    try:
        if os.name == "nt":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            s = MS(); s.dwLength = ctypes.sizeof(MS)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
                return None
            return int(s.ullAvailPhys // (1024 * 1024))
        if sys.platform == "darwin":
            return parse_vm_stat(subprocess.check_output(["vm_stat"], text=True, timeout=10))
        with open("/proc/meminfo", encoding="utf-8") as f:
            return parse_meminfo(f.read())
    except Exception:
        return None


def current_run():
    try:
        with open(wf_build.CUR, encoding="utf-8") as f:
            t = json.load(f).get("task_id")
        return t if isinstance(t, str) and t else "none"
    except Exception:
        return "none"


def update(run, step, fn):
    """Locked read-modify-write of this step's counters; other runs' counters are dropped."""
    def go(d):
        if not isinstance(d, dict):
            raise ValueError("counter file is not an object")
        if d.get("run") != run or not isinstance(d.get("steps"), dict):
            d.clear(); d.update({"run": run, "steps": {}})
        c = d["steps"].get(step)
        if not isinstance(c, dict):
            c = {}
        for k in ("reruns", "waits"):
            if not isinstance(c.get(k), int) or isinstance(c.get(k), bool) or c[k] < 0:
                c[k] = 0
        d["steps"][step] = c
        return fn(c)
    try:
        return wf_build.locked_update(COUNTERS, go, {})
    except ValueError:  # corrupt counter file: start afresh
        try: os.unlink(COUNTERS)
        except OSError: pass
        return wf_build.locked_update(COUNTERS, go, {})


def wait_for_memory(cfg):
    """Return (free_mb, available). Never holds a lock."""
    limit = clock() + min(cfg["wait_seconds"], MAX_WAIT)
    while True:
        free = measure_free_mb()
        if free is None:
            sleep(UNMEASURABLE_SLEEP)
            return None, True
        if free >= cfg["min_free_mb"]:
            return free, True
        left = limit - clock()
        if left <= 0:
            return free, False
        sleep(min(POLL, left))


def cmd_wait(step):
    cfg, run = load_config(), current_run()
    over, n = update(run, step, lambda c: (c["reruns"] >= cfg["max_reruns"], c["reruns"]))
    if over:
        wf_auto.record("memory", "limits")
        return 75, {"free_mb": None, "ok": False, "attempt": n}
    free, ok = wait_for_memory(cfg)

    def settle(c):
        if ok:
            c["reruns"] += 1; c["waits"] = 0
            return 0, c["reruns"]
        if c["waits"] >= cfg["max_waits"]:
            return 75, c["reruns"]
        c["waits"] += 1
        return 1, c["reruns"]
    code, n = update(run, step, settle)
    wf_auto.record("memory", {0: "reruns", 1: "waits"}.get(code, "limits"))
    return code, {"free_mb": free, "ok": code == 0, "attempt": n}


def parse_exit(s):
    try:
        return int(s, 0)
    except ValueError:
        try:
            return int(s, 10)
        except ValueError:
            raise argparse.ArgumentTypeError("invalid exit code: %r" % s)


def main(argv=None):
    p = argparse.ArgumentParser(); sp = p.add_subparsers(dest="cmd", required=True)
    a = sp.add_parser("wait"); a.add_argument("--step", required=True)
    a = sp.add_parser("classify"); a.add_argument("--exit", dest="code", type=parse_exit, required=True)
    z = p.parse_args(argv)
    if z.cmd == "classify":
        print(json.dumps({"exit": z.code, "oom": z.code in OOM_EXITS}))
        return 0
    code, out = cmd_wait(z.step)
    print(json.dumps(out))
    return code


if __name__ == "__main__":
    sys.exit(main())
