"""Parallel child-run test for wf-build (wf_parallel.py): python3 tests/parallel_test.py (from anywhere).
Standard library only; not installed. Runs the source wf_parallel.py with the current interpreter, with HOME pointed at a
throwaway folder, inside throwaway git repositories, with fake children (WF_BUILD_CHILD_CMD). Exit 0 when every check
passes, 1 otherwise."""
import ast, json, os, shutil, stat, subprocess, sys, tempfile, time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "payload" / "skills" / "wf-build" / "scripts"
WF_BUILD = SCRIPTS / "wf_build.py"
WF_PARALLEL = SCRIPTS / "wf_parallel.py"
sys.path.insert(0, str(SCRIPTS))
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
import wf_build  # noqa: E402
import wf_parallel as wp  # noqa: E402

failures, passed = [], 0
PY = sys.executable

FAKE_CHILD = r'''
import os, sys, json, subprocess, time
cid = os.environ["WF_BUILD_CHILD_ID"]
beh = json.load(open(os.environ["FAKE_BEHAVIORS"]))[cid]
sd = os.environ["WF_BUILD_STATE_DIR"]
def g(*a): return subprocess.run(["git", *a], check=True, capture_output=True, text=True)
def wfb(*a): return subprocess.run([sys.executable, "-B", os.environ["FAKE_WFB"], *a], capture_output=True, text=True)
r = wfb("init", "--title", "t")
obs = {"cwd": os.getcwd(), "state": sd, "init_rc": r.returncode, "child_env": os.environ.get("WF_BUILD_CHILD"),
       "has_task": os.path.exists(os.path.join(sd, "current-task.json")), "t_start": time.time()}
json.dump(obs, open(os.path.join(sd, "observed.json"), "w"))
if beh.get("pre_dirty"): open("untracked.tmp", "w").write("x")
time.sleep(beh.get("sleep", 0))
for p, c in beh.get("files", {}).items():
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    open(p, "w", newline="\n").write(c)
for a, b in beh.get("mv", {}).items():
    os.makedirs(os.path.dirname(b) or ".", exist_ok=True); g("mv", a, b)
if (beh.get("files") or beh.get("mv")) and beh.get("commit", True):
    g("add", "-A"); g("commit", "-q", "-m", "child " + cid)
if beh.get("dirty"): open("untracked.tmp", "w").write("x")
if beh.get("newfup"):
    wfb("followup-add", "--json", json.dumps({"id": "N1", "objective": "o", "worker_class": "mechanical", "owned_paths": ["n"],
        "forbidden_paths": [], "acceptance": ["a"], "verify": ["true"], "risk": "R0"}))
obs["t_end"] = time.time()
json.dump(obs, open(os.path.join(sd, "observed.json"), "w"))
if beh.get("result", "green"): wfb("child-result", "--status", beh.get("result", "green"), "--summary", "done")
if beh.get("rawfups") is not None:
    rp = os.path.join(sd, "result.json"); d = json.load(open(rp)); d["new_followups"] = beh["rawfups"]; json.dump(d, open(rp, "w"))
sys.exit(beh.get("exit", 0))
'''

CHECK_PY = ("import os, sys\n"
            "if os.path.exists('bad.flag'): sys.exit(1)\n"
            "if os.path.exists('x.flag') and os.path.exists('y.flag'): sys.exit(1)\n"
            "if os.path.exists('dirty.flag'): open('shared.txt', 'a').write('touched by check\\n')\n")


def check(name, condition, detail=""):
    global passed
    if condition: passed += 1
    else: failures.append(f"{name}{': ' + str(detail) if detail else ''}")


def rmtree(path):
    def onerr(fn, p, exc):
        try:
            os.chmod(p, stat.S_IWRITE); fn(p)
        except OSError:
            pass
    for _ in range(5):
        shutil.rmtree(path, onerror=onerr)
        if not os.path.exists(path): return
        time.sleep(0.5)


def poll(fn, timeout=40, interval=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v: return v
        time.sleep(interval)
    return None


def kill(pid):
    if os.name == "nt": subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        import signal
        os.kill(pid, signal.SIGKILL)


class Ctx:
    def __init__(self, tmp):
        self.tmp = tmp
        self.home = tmp / "home"; self.home.mkdir()
        self.base = {k: v for k, v in os.environ.items() if not k.startswith("WF_BUILD_")}
        self.fake = tmp / "fake_child.py"
        self.fake.write_text(FAKE_CHILD, encoding="utf-8")
        self.beh_file = tmp / "behaviors.json"
        self.beh = {}
        self.repos = []
        self.roots = {}

    def cfg(self, cap):
        p = self.tmp / f"routing-{cap}.json"
        p.write_text(json.dumps({"parallelism": {"children": cap}}), encoding="utf-8")
        return p

    def env(self, cap=2, extra=None):
        e = {**self.base, "HOME": str(self.home), "USERPROFILE": str(self.home), "WF_BUILD_CONFIG": str(self.cfg(cap)),
             "WF_BUILD_CHILD_CMD": json.dumps([PY, "-B", str(self.fake)]), "FAKE_BEHAVIORS": str(self.beh_file),
             "FAKE_WFB": str(WF_BUILD), "PYTHONDONTWRITEBYTECODE": "1"}
        e.update(extra or {})
        return e

    def sh(self, args, cwd, extra=None):
        p = subprocess.run(args, cwd=cwd, env=self.env(extra=extra), capture_output=True, encoding="utf-8")
        return p.returncode, p.stdout, p.stderr

    def git(self, cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, env=self.env(), capture_output=True, encoding="utf-8").stdout.strip()

    def repo(self, name, claude=None, fups=()):
        r = self.tmp / name
        r.mkdir()
        for a in (["init", "-q"], ["config", "user.name", "t"], ["config", "user.email", "t@example.com"], ["config", "core.autocrlf", "false"]):
            self.git(r, *a)
        (r / "check.py").write_text(CHECK_PY, encoding="utf-8")
        (r / "shared.txt").write_text("l1\nl2\nl3\n", encoding="utf-8", newline="\n")
        (r / "protected").mkdir(); (r / "protected" / "keep.txt").write_text("k", encoding="utf-8")
        (r / "CLAUDE.md").write_text(claude or self.claude(), encoding="utf-8")
        self.git(r, "add", "-A"); self.git(r, "commit", "-q", "-m", "init")
        self.repos.append(r)
        for fid, owned in fups:
            self.seed(r, fid, owned)
        return r

    @staticmethod
    def claude(affected=None, unit=None):
        aff = affected or f'"{PY}" check.py'
        uni = unit or f'"{PY}" check.py unit'
        return f'# t\nwf_build:\n  affected: "{aff}"\n  unit: "{uni}"\n  lint: "n/a"\n  protected_paths:\n    - "protected/**"\n'

    def seed(self, repo, fid, owned, status="ejected", risk="R1"):
        pkt = {"id": fid, "objective": "x", "worker_class": "mechanical", "owned_paths": owned, "forbidden_paths": [],
               "acceptance": ["y"], "verify": ["true"], "risk": risk}
        rc, _, err = self.sh([PY, "-B", str(WF_BUILD), "followup-add", "--json", json.dumps(pkt)], repo)
        rc2, err2 = 0, ""
        if status != "pending":
            rc2, _, err2 = self.sh([PY, "-B", str(WF_BUILD), "followup-result", "--id", fid, "--status", status], repo)
        check(f"seed {fid}", rc == 0 and rc2 == 0, err + err2)

    def run(self, repo, args, cap=2, extra=None):
        p = subprocess.run([PY, "-B", str(WF_PARALLEL), *args], cwd=repo, env=self.env(cap, extra), capture_output=True, encoding="utf-8")
        try: obj = json.loads(p.stdout)
        except ValueError: obj = {"unparsed": p.stdout, "stderr": p.stderr}
        return p.returncode, obj

    def root(self, repo, extra=None):
        key = (str(repo), json.dumps(extra, sort_keys=True))
        if key not in self.roots: self.roots[key] = self._root(repo, extra)
        return self.roots[key]

    def _root(self, repo, extra=None):
        p = subprocess.run([PY, "-B", "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\nimport wf_build; print(wf_build.ROOT)"],
                           cwd=repo, env=self.env(extra=extra), capture_output=True, encoding="utf-8")
        return Path(p.stdout.strip())

    def reg(self, repo):
        for _ in range(10):
            try: return json.loads((self.root(repo) / "children.json").read_text(encoding="utf-8"))
            except (OSError, ValueError): time.sleep(0.1)
        return None

    def fups(self, repo):
        return {q["id"]: q for q in json.loads((self.root(repo) / "followups.json").read_text(encoding="utf-8"))["items"]}

    def set_beh(self, **by_fid):
        self.beh.update({wp.child_id([fid]): b for fid, b in by_fid.items()})
        self.beh_file.write_text(json.dumps(self.beh), encoding="utf-8")

    def batch_file(self, name, items):
        p = self.tmp / name
        p.write_text(json.dumps({"batch": [{"id": wp.child_id([f]), "followup_ids": [f], "owned_paths": o, "forbidden_paths": [],
                                            "risk": risk, "checks": []} for f, o, risk in items]}), encoding="utf-8")
        return p

    def settle(self, repo, cap=2, total=90):
        end = time.time() + total
        s = {}
        while time.time() < end:
            _, s = self.run(repo, ["wait", "--timeout", "10"], cap)
            if s.get("settled"): return s
        return s

    def cleanup(self):
        for r in self.repos:
            try:
                reg = self.reg(r)
                if reg and not wp.settled(reg): self.run(r, ["abort"])
            except Exception:
                pass


def statuses(s):
    return {c["id"]: c["status"] for c in s.get("children", [])}


def cid(f):
    return wp.child_id([f])


def exists_in(repo, rel):
    return (Path(repo) / rel).exists()


def t_disabled(cx):
    r = cx.repo("dis", fups=[("d1", ["d1"])])
    bf = cx.batch_file("dis.json", [("d1", ["d1"], "R1")])
    rc, o = cx.run(r, ["propose"], cap=0)
    check("AC7 propose disabled at children=0", rc == 0 and o.get("disabled") is True and o["batch"] == [] and o["cap"] == 0 and o["reason"], o)
    rc, o = cx.run(r, ["start", "--batch", str(bf)], cap=0)
    check("AC7 start refuses when disabled", rc == 1 and "error" in o and len(o) == 1, o)
    sd = str(cx.tmp / "childsd")
    rc, o = cx.run(r, ["propose"], extra={"WF_BUILD_CHILD": "1", "WF_BUILD_STATE_DIR": sd})
    check("AC7 propose disabled in a child session", rc == 0 and o["disabled"] and o["reason"] == "child session" and o["batch"] == [], o)
    rc, o = cx.run(r, ["start", "--batch", str(bf)], extra={"WF_BUILD_CHILD": "1", "WF_BUILD_STATE_DIR": sd})
    check("AC7 start refuses in a child session", rc == 1 and "error" in o, o)
    rc, o = cx.run(r, ["propose"], extra={"WF_BUILD_CHILD": "1"})
    check("child session without state dir is a JSON error", rc == 1 and list(o) == ["error"], o)
    for label, val in (("string", "2"), ("negative", -1), ("bool", True), ("float", 1.5)):
        p = cx.tmp / "bad.json"
        p.write_text(json.dumps({"parallelism": {"children": val}}), encoding="utf-8")
        rc, o = cx.run(r, ["propose"], extra={"WF_BUILD_CONFIG": str(p)})
        check(f"invalid children value ({label}) disables", rc == 0 and o["disabled"] and o["cap"] == 0, o)
    rc, o = cx.run(r, ["propose"], extra={"WF_BUILD_CONFIG": str(cx.tmp / "missing.json")})
    check("missing config disables", rc == 0 and o["disabled"], o)
    (r / "CLAUDE.md").write_text(cx.claude(affected="n/a", unit="n/a"), encoding="utf-8")
    rc, o = cx.run(r, ["propose"])
    check("no checks in CLAUDE.md disables", rc == 0 and o["disabled"] and "no checks" in o["reason"], o)
    rc, o = cx.run(r, ["frobnicate"])
    check("bad subcommand is a JSON error", rc == 1 and list(o) == ["error"], o)


def t_propose_and_offload(cx):
    r = cx.repo("prop", fups=[("a1", ["src/a"]), ("a2", ["src/a/b"]), ("a3", ["docs"]), ("a4", ["src/ab"])])
    cx.seed(r, "p1", ["zz"], status="pending")
    cx.seed(r, "o1", ["yy"], status="offloaded")
    out = cx.tmp / "prop-out.json"
    rc, o = cx.run(r, ["propose", "--out", str(out)])
    ids = sorted(tuple(b["followup_ids"]) for b in o.get("batch", []))
    check("propose groups overlapping paths, separates disjoint", rc == 0 and ids == [("a1", "a2"), ("a3",), ("a4",)], o)
    check("propose ids are deterministic", sorted(b["id"] for b in o["batch"]) == sorted([wp.child_id(["a1", "a2"]), wp.child_id(["a3"]), wp.child_id(["a4"])]) and
          cx.run(r, ["propose"])[1] == o, o)
    check("propose checks come from CLAUDE.md", all(b["checks"] == [f'"{PY}" check.py', f'"{PY}" check.py unit'] for b in o["batch"]), o)
    check("propose only lists ejected items", all(f not in b["followup_ids"] for b in o["batch"] for f in ("p1", "o1")), o)
    check("propose --out writes the batch", json.loads(out.read_text(encoding="utf-8")) == {"batch": o["batch"]})
    check("propose reports risk and paths", all(b["risk"] == "R1" and b["forbidden_paths"] == [] for b in o["batch"]) and
          [b for b in o["batch"] if b["followup_ids"] == ["a1", "a2"]][0]["owned_paths"] == ["src/a", "src/a/b"], o)
    (r / "CLAUDE.md").write_text(cx.claude(affected="same cmd", unit="same cmd"), encoding="utf-8")
    rc, o2 = cx.run(r, ["propose"])
    check("propose de-duplicates checks", o2["batch"][0]["checks"] == ["same cmd"], o2)
    (r / "CLAUDE.md").write_text(cx.claude(), encoding="utf-8")
    cx.beh_file.write_text("{}", encoding="utf-8")
    cx.beh.update({b["id"]: {"files": {b["owned_paths"][0] + "/f.txt": "z\n"}} for b in o["batch"]})
    cx.beh_file.write_text(json.dumps(cx.beh), encoding="utf-8")
    # start validation
    bad = cx.tmp / "badbatch.json"
    bad.write_text(json.dumps({"batch": [{"id": "cdead00", "followup_ids": ["a3"], "owned_paths": ["docs"]}]}), encoding="utf-8")
    rc, e = cx.run(r, ["start", "--batch", str(bad)])
    check("start refuses an unknown batch id", rc == 1 and "error" in e, e)
    nb = cx.batch_file("nb.json", [("p1", ["zz"], "R1")])
    rc, e = cx.run(r, ["start", "--batch", str(nb)])
    check("start refuses a follow-up that is not ejected", rc == 1 and "error" in e, e)
    (r / "check.py").write_text(CHECK_PY + "# dirty\n", encoding="utf-8")
    rc, e = cx.run(r, ["start", "--batch", str(out)])
    check("start refuses a parent with tracked changes", rc == 1 and "error" in e, e)
    cx.git(r, "checkout", "--", "check.py")
    rc, s = cx.run(r, ["start", "--batch", str(out)])
    check("start succeeds and reports started ids", rc == 0 and sorted(s.get("started", [])) == sorted(b["id"] for b in o["batch"]) and s.get("supervisor_pid"), s)
    rc, e = cx.run(r, ["start", "--batch", str(out)])
    check("start refuses while children are active", rc == 1 and "error" in e, e)
    rc, p2 = cx.run(r, ["propose"])
    check("offloaded items are not re-proposed after start", rc == 0 and p2["batch"] == [], p2)
    s = cx.settle(r)
    check("propose-start run settles", s.get("settled") is True and set(statuses(s).values()) == {"integrated"},
          (s, [(Path(c["log_path"]).read_text(errors="replace")[-600:]) for c in cx.reg(r)["children"]]))


def t_cap(cx):
    r = cx.repo("cap", fups=[("k1", ["k1"]), ("k2", ["k2"]), ("k3", ["k3"])])
    cx.set_beh(**{f: {"sleep": 2.5, "files": {f + "/f.txt": "z\n"}} for f in ("k1", "k2", "k3")})
    bf = cx.batch_file("cap.json", [(f, [f], "R1") for f in ("k1", "k2", "k3")])
    rc, s = cx.run(r, ["start", "--batch", str(bf)], cap=2)
    check("cap: start", rc == 0, s)
    t0 = time.time()
    rc, w = cx.run(r, ["wait", "--timeout", "1"], cap=2)
    check("wait --timeout returns within the timeout and is not settled", rc == 0 and w["settled"] is False and time.time() - t0 < 8, (time.time() - t0, w))
    maxrun, saw_queued_with_two, samples = 0, False, 0
    end = time.time() + 60
    while time.time() < end:
        _, st = cx.run(r, ["status"], cap=2)
        samples += 1
        n = sum(1 for c in st["children"] if c["status"] == "running")
        maxrun = max(maxrun, n)
        if n == 2 and any(c["status"] == "queued" for c in st["children"]): saw_queued_with_two = True
        if st["settled"]: break
    check("AC3 never more than 2 running", maxrun <= 2 and samples > 3, (maxrun, samples))
    check("AC3 two ran at once while the third waited", saw_queued_with_two)
    _, w = cx.run(r, ["wait", "--timeout", "30"], cap=2)
    check("wait reports settled when done", w["settled"] is True and set(statuses(w).values()) == {"integrated"}, w)
    obs = {f: json.loads((cx.root(r) / "children" / cid(f) / "observed.json").read_text(encoding="utf-8")) for f in ("k1", "k2", "k3")}
    order = sorted(obs.values(), key=lambda o: o["t_start"])
    check("AC3 all three ran, third started after one finished", all("t_end" in o for o in order) and order[2]["t_start"] >= min(order[0]["t_end"], order[1]["t_end"]), order)


def t_bad_children(cx):
    names = {"red": ["red"], "nocommit": ["nocommit"], "dirty": ["dirty"], "cf": ["cf", "bad.flag"]}
    r = cx.repo("bad", fups=[(n, o) for n, o in names.items()])
    cx.set_beh(red={"files": {"red/f.txt": "z\n"}, "result": "red"}, nocommit={}, dirty={"files": {"dirty/f.txt": "z\n"}, "dirty": True},
               cf={"files": {"cf/f.txt": "z\n", "bad.flag": "1"}})
    bf = cx.batch_file("bad.json", [(n, o, "R1") for n, o in names.items()])
    head = cx.git(r, "rev-parse", "HEAD")
    rc, s = cx.run(r, ["start", "--batch", str(bf)], cap=4)
    check("bad: start", rc == 0, s)
    s = cx.settle(r, cap=4)
    st = statuses(s)
    check("AC5 red, no-commit, dirty and failing-check children need the user", all(st.get(cid(n)) == "needs_user" for n in names), s)
    reasons = {c["id"]: c["reason"] for c in s["children"]}
    check("AC5 reasons name the cause", "green" in reasons[cid("red")] and "no commits" in reasons[cid("nocommit")] and "not clean" in reasons[cid("dirty")]
          and "check failed" in reasons[cid("cf")] and "check.py" in reasons[cid("cf")], reasons)
    f = cx.fups(r)
    check("AC5 follow-ups blocked with evidence", all(f[n]["status"] == "blocked" and f[n]["evidence"] == reasons[cid(n)] for n in names), f)
    reg = cx.reg(r)
    check("AC5 branches and worktrees kept", all(Path(c["worktree"]).is_dir() and cx.git(r, "rev-parse", "--verify", "--quiet", "refs/heads/" + c["branch"]) for c in reg["children"]))
    rc, a = cx.run(r, ["apply"])
    check("AC5 apply with nothing integrated is empty", rc == 0 and a == {"applied": [], "merge_sha": None}, a)
    check("AC5 parent branch unchanged", cx.git(r, "rev-parse", "HEAD") == head)
    rc, s2 = cx.run(r, ["status"], cap=4)
    check("status after settling reports no supervisor", s2["supervisor"] == "none" and s2["restarted"] is False, s2)


def t_pairs(cx):
    fl = ["g1", "pm1", "pm2", "cfl1", "cfl2"]
    r = cx.repo("pairs", fups=[("g1", ["g1"]), ("pm1", ["x.flag"]), ("pm2", ["y.flag"]), ("cfl1", ["shared.txt"]), ("cfl2", ["shared.txt"])])
    cx.set_beh(g1={"files": {"g1/f.txt": "g\n"}, "newfup": True}, pm1={"files": {"x.flag": "1"}}, pm2={"files": {"y.flag": "1"}},
               cfl1={"files": {"shared.txt": "l1\nAAA\nl3\n"}}, cfl2={"files": {"shared.txt": "l1\nBBB\nl3\n"}})
    bf = cx.batch_file("pairs.json", [("g1", ["g1"], "R1"), ("pm1", ["x.flag"], "R1"), ("pm2", ["y.flag"], "R1"),
                                      ("cfl1", ["shared.txt"], "R1"), ("cfl2", ["shared.txt"], "R1")])
    before = cx.fups(r)
    rc, s = cx.run(r, ["start", "--batch", str(bf)], cap=5)
    check("pairs: start", rc == 0, s)
    after = cx.fups(r)
    changed = {k for k in before if {a: b for a, b in before[k].items() if a != "updated_at"} != {a: b for a, b in after[k].items() if a != "updated_at"}}
    check("AC2 start changes only the offloaded marking", changed == set(fl) and all(
        after[k]["status"] == "offloaded" and after[k]["child_id"] == cid(k) and
        {a: b for a, b in after[k].items() if a not in ("status", "child_id")} == {a: b for a, b in before[k].items() if a != "status"} for k in fl), (changed, after))
    s = cx.settle(r, cap=5)
    st = statuses(s)
    check("pairs: settled", s.get("settled") is True, s)
    reg = cx.reg(r)
    check("AC2 distinct worktrees, branches and state dirs", all(len({c[k] for c in reg["children"]}) == 5 for k in ("worktree", "branch", "state_dir")), reg["children"])
    root = cx.root(r)
    ok = True
    for f in fl:
        c = [x for x in reg["children"] if x["id"] == cid(f)][0]
        o = json.loads((Path(c["state_dir"]) / "observed.json").read_text(encoding="utf-8"))
        ok = ok and os.path.normcase(os.path.realpath(o["state"])) == os.path.normcase(os.path.realpath(c["state_dir"])) and o["child_env"] == "1" and \
            o["init_rc"] == 0 and o["has_task"] and os.path.normcase(os.path.realpath(o["cwd"])) == os.path.normcase(os.path.realpath(c["worktree"])) and \
            (Path(c["state_dir"]) / "current-task.json").is_file()
    check("AC2 child sees its own state dir and worktree; wf_build writes there", ok)
    check("AC2 parent state has no child task file", not (root / "current-task.json").exists())
    check("AC4 green in-scope R1 child integrated", st[cid("g1")] == "integrated", s)
    for a, b, tag in (("pm1", "pm2", "post-merge"), ("cfl1", "cfl2", "conflict")):
        pair = sorted([st[cid(a)], st[cid(b)]])
        check(f"AC5 {tag} pair: one integrated, one needs_user", pair == ["integrated", "needs_user"], pair)
    loser_pm = [f for f in ("pm1", "pm2") if st[cid(f)] == "needs_user"][0]
    loser_cf = [f for f in ("cfl1", "cfl2") if st[cid(f)] == "needs_user"][0]
    winner_pm = "pm1" if loser_pm == "pm2" else "pm2"
    winner_cf = "cfl1" if loser_cf == "cfl2" else "cfl2"
    reasons = {c["id"]: c["reason"] for c in s["children"]}
    check("AC5 post-merge failure reason", "after merge" in reasons[cid(loser_pm)] and "check failed" in reasons[cid(loser_pm)], reasons)
    check("AC5 conflict reason", "conflict" in reasons[cid(loser_cf)], reasons)
    iw = reg["integration_worktree"]
    check("AC5 integration tree passes checks after revert", subprocess.run(f'"{PY}" check.py', shell=True, cwd=iw).returncode == 0)
    check("AC5 integration tree is clean and lacks the loser", cx.git(iw, "status", "--porcelain") == "" and not exists_in(iw, "y.flag" if loser_pm == "pm2" else "x.flag"))
    f = cx.fups(r)
    check("AC5 losers' follow-ups blocked", f[loser_pm]["status"] == "blocked" and f[loser_cf]["status"] == "blocked" and f[loser_pm]["evidence"] == reasons[cid(loser_pm)], f)
    check("AC5 losers keep branch and worktree", all(Path(c["worktree"]).is_dir() for c in reg["children"] if c["id"] in (cid(loser_pm), cid(loser_cf))))
    rc, a = cx.run(r, ["apply"])
    check("AC4 apply applies the integrated children", rc == 0 and sorted(a.get("applied", [])) == sorted([cid("g1"), cid(winner_pm), cid(winner_cf)]) and a.get("merge_sha"), a)
    check("AC4 parent branch now has the change", exists_in(r, "g1/f.txt") and cx.git(r, "rev-parse", "HEAD") == a["merge_sha"] and
          exists_in(r, "x.flag" if winner_pm == "pm1" else "y.flag") and not exists_in(r, "y.flag" if winner_pm == "pm1" else "x.flag"))
    check("AC5 loser change not applied", (r / "shared.txt").read_text(encoding="utf-8").count("BBB" if loser_cf == "cfl2" else "AAA") == 0)
    f = cx.fups(r)
    check("AC4 follow-up passes with evidence", f["g1"]["status"] == "pass" and f["g1"]["evidence"] == f"child {cid('g1')} applied {a['merge_sha']}", f["g1"])
    c1 = [c for c in reg["children"] if c["id"] == cid("g1")][0]
    check("AC4 worktree removed and branch deleted", not Path(c1["worktree"]).exists() and
          not cx.git(r, "rev-parse", "--verify", "--quiet", "refs/heads/" + c1["branch"]))
    nid = f"{cid('g1')}/N1"
    check("AC4 new follow-ups copied back", nid in f and f[nid]["status"] == "pending" and f[nid]["origin"] == f"child {cid('g1')}", f.get(nid))
    check("AC4 children marked applied", {c["id"]: c["status"] for c in cx.reg(r)["children"]}[cid("g1")] == "applied")
    rc, a2 = cx.run(r, ["apply"])
    check("second apply applies nothing", rc == 0 and a2["applied"] == [], a2)
    check("AC5 losers still kept after apply", all(Path(c["worktree"]).is_dir() for c in reg["children"] if c["id"] in (cid(loser_pm), cid(loser_cf))))
    rc, e = cx.run(r, ["approve", cid("g1")])
    check("apply --child refuses a child that is not needs_approval", rc == 1 and "error" in e, e)
    cx.git(r, "checkout", "-q", "-b", "other")
    rc, e = cx.run(r, ["apply"])
    check("apply refuses on another branch", rc == 1 and "error" in e, e)


def t_approval(cx):
    r = cx.repo("appr", fups=[("r2", ["r2"]), ("prot", ["protected"]), ("out", ["o1"]), ("g2", ["g2"])])
    cx.set_beh(r2={"files": {"r2/f.txt": "z\n"}}, prot={"files": {"protected/x.txt": "z\n"}}, out={"files": {"elsewhere/y.txt": "z\n"}},
               g2={"files": {"g2/f.txt": "z\n"}})
    bf = cx.batch_file("appr.json", [("r2", ["r2"], "R2"), ("prot", ["protected"], "R1"), ("out", ["o1"], "R1"), ("g2", ["g2"], "R1")])
    rc, s = cx.run(r, ["start", "--batch", str(bf)], cap=4)
    check("approval: start", rc == 0, s)
    s = cx.settle(r, cap=4)
    st = statuses(s)
    check("AC8 R2, protected and outside-scope children need approval", [st.get(cid(f)) for f in ("r2", "prot", "out", "g2")] == ["needs_approval"] * 3 + ["integrated"], s)
    reg = cx.reg(r)
    iw = reg["integration_worktree"]
    check("AC8 not merged into integration", exists_in(iw, "g2/f.txt") and not any(exists_in(iw, p) for p in ("r2/f.txt", "protected/x.txt", "elsewhere/y.txt")))
    f = cx.fups(r)
    check("AC8 needs_approval keeps follow-ups offloaded", all(f[x]["status"] == "offloaded" for x in ("r2", "prot", "out")), f)
    rc, a = cx.run(r, ["apply"])
    check("apply without --child leaves approval children out", a.get("applied") == [cid("g2")] and not exists_in(r, "r2/f.txt"), a)
    for fid, path in (("r2", "r2/f.txt"), ("prot", "protected/x.txt"), ("out", "elsewhere/y.txt")):
        rc, a = cx.run(r, ["approve", cid(fid)])
        f = cx.fups(r)
        check(f"AC8 apply --child {fid} merges and applies", rc == 0 and a.get("applied") == [cid(fid)] and exists_in(r, path) and f[fid]["status"] == "pass", (a, f[fid]))
    check("AC8 children end applied", set(statuses(cx.run(r, ["status"])[1]).values()) == {"applied"})


def t_supervisor_death(cx):
    r = cx.repo("kill", fups=[("kd", ["kd"])])
    cx.set_beh(kd={"sleep": 5, "files": {"kd/f.txt": "z\n"}})
    bf = cx.batch_file("kill.json", [("kd", ["kd"], "R1")])
    rc, s = cx.run(r, ["start", "--batch", str(bf)])
    check("K6: start", rc == 0, s)
    reg = poll(lambda: (lambda g: g if g and g["children"][0]["status"] == "running" else None)(cx.reg(r)), 40)
    check("K6: child running", reg is not None)
    if reg is None: return
    sp = reg["supervisor_pid"]
    check("K6: real detached supervisor is alive", wf_build.pid_alive(sp))
    kill(sp)
    check("K6: supervisor killed", poll(lambda: not wf_build.pid_alive(sp), 15))
    rc, st = cx.run(r, ["status"])
    check("K6 status reports dead supervisor and restarts it", st.get("supervisor") == "dead" and st.get("restarted") is True, st)
    s = cx.settle(r)
    check("K8 work completes after the restart", set(statuses(s).values()) == {"integrated"}, s)
    check("K8 child result integrated", exists_in(cx.reg(r)["integration_worktree"], "kd/f.txt"))
    # K8: registry records a dead supervisor before any child was launched
    r2 = cx.repo("kill2", fups=[("ke", ["ke"])])
    cx.set_beh(ke={"files": {"ke/f.txt": "z\n"}})
    bf2 = cx.batch_file("kill2.json", [("ke", ["ke"], "R1")])
    cx.run(r2, ["start", "--batch", str(bf2)])
    reg2 = cx.reg(r2)
    kill(reg2["supervisor_pid"])
    poll(lambda: not wf_build.pid_alive(reg2["supervisor_pid"]), 15)
    s = cx.settle(r2)
    check("K8 queued work completes after the supervisor dies early", set(statuses(s).values()) <= {"integrated"} and s.get("settled") is True and
          len(s["children"]) == 1, s)


def t_exit_without_result(cx):
    r = cx.repo("nores", fups=[("nr", ["nr"])])
    cx.set_beh(nr={"files": {"nr/f.txt": "z\n"}, "result": None})
    rc, s = cx.run(r, ["start", "--batch", str(cx.batch_file("nr.json", [("nr", ["nr"], "R1")]))])
    s = cx.settle(r)
    check("child exiting without a result fails and blocks its follow-up", statuses(s) == {cid("nr"): "failed"} and cx.fups(r)["nr"]["status"] == "blocked", (s, cx.fups(r)["nr"]))
    rc, s = cx.run(r, ["start", "--batch", str(cx.batch_file("nr.json", [("nr", ["nr"], "R1")]))])
    check("start refuses a blocked follow-up", rc == 1, s)


def t_abort(cx):
    r = cx.repo("abort", fups=[("ab1", ["ab1"]), ("ab2", ["ab2"])])
    cx.set_beh(ab1={"sleep": 60, "files": {"ab1/f.txt": "z\n"}}, ab2={"sleep": 60, "pre_dirty": True})
    head = cx.git(r, "rev-parse", "HEAD")
    bf = cx.batch_file("abort.json", [("ab1", ["ab1"], "R1"), ("ab2", ["ab2"], "R1")])
    rc, s = cx.run(r, ["start", "--batch", str(bf)], cap=2)
    check("abort: start", rc == 0, s)
    reg = poll(lambda: (lambda g: g if g and all(c["status"] == "running" for c in g["children"]) else None)(cx.reg(r)), 40)
    check("abort: both running", reg is not None)
    if reg is None: return
    poll(lambda: all((Path(c["state_dir"]) / "observed.json").exists() for c in cx.reg(r)["children"]) and (Path(reg["children"][1]["worktree"]) / "untracked.tmp").exists(), 20)
    pids = [c["pid"] for c in reg["children"]] + [reg["supervisor_pid"]]
    rc, a = cx.run(r, ["abort"], cap=2)
    w2 = [c for c in reg["children"] if c["id"] == cid("ab2")][0]["worktree"]
    w1 = [c for c in reg["children"] if c["id"] == cid("ab1")][0]["worktree"]
    check("abort reports the children", rc == 0 and sorted(a.get("aborted", [])) == sorted([cid("ab1"), cid("ab2")]), a)
    check("abort stops the child and supervisor processes", poll(lambda: not any(wf_build.pid_alive(p) for p in pids), 15))
    check("abort removes clean worktrees and keeps dirty ones", not Path(w1).exists() and Path(w2).is_dir() and [os.path.normcase(p) for p in a["kept_worktrees"]] == [os.path.normcase(w2)], a)
    check("abort keeps every branch", all(cx.git(r, "rev-parse", "--verify", "--quiet", "refs/heads/" + c["branch"]) for c in reg["children"]))
    f = cx.fups(r)
    check("abort returns follow-ups to ejected", f["ab1"]["status"] == "ejected" and f["ab2"]["status"] == "ejected", f)
    root = cx.root(r)
    check("abort archives the registry", not (root / "children.json").exists() and len(list(root.glob("children.2*.json"))) == 1)
    check("abort leaves the parent untouched", cx.git(r, "rev-parse", "HEAD") == head)
    rc, st = cx.run(r, ["status"])
    check("status after abort", st == {"supervisor": "none", "restarted": False, "settled": True, "children": []}, st)
    rc, e = cx.run(r, ["abort"])
    check("abort without a run is an error", rc == 1 and "error" in e, e)


def t_git_helper(cx):
    r = cx.repo("gh")
    cx.git(r, "branch", "side")
    check("K9 allowed set is pinned", wp.GIT_ALLOWED == {"worktree": ("add", "remove", "prune"), "merge": None, "commit": None, "restore": None, "rev-parse": None,
                                                         "rev-list": None, "status": None, "diff": None, "log": None, "branch": None, "symbolic-ref": None})
    check("K9 forbidden set is pinned", wp.GIT_FORBIDDEN == {"--force", "-f", "-D", "--hard", "reset", "push", "pull", "fetch", "clean", "checkout"})
    check("K9 helper runs allowed commands", wp.git(["rev-parse", "--abbrev-ref", "HEAD"], r).out != "" and wp.git(["branch", "-d", "side"], r).rc == 0)
    bad = [["reset", "--hard"], ["push"], ["pull"], ["fetch"], ["clean", "-fd"], ["checkout", "x"], ["revert", "HEAD"], ["add", "."], ["stash"],
           ["config", "x", "y"], ["tag", "x"], ["rm", "x"], ["worktree", "list"], ["worktree"], [], ["branch", "-D", "x"], ["branch", "-d", "-f", "x"],
           ["worktree", "remove", "--force", "p"], ["worktree", "remove", "-f", "p"], ["worktree", "add", "-f", "p"], ["merge", "--hard", "x"],
           ["status", "reset"], ["status", "checkout"], ["merge", "push"], ["branch", "--force=1"], ["worktree", "remove", "-ff", "p"]]
    refused = []
    for a in bad:
        try: wp.git(a, r); refused.append(False)
        except wp.GitRefused: refused.append(True)
    check("K9 helper refuses forbidden tokens and subcommands", all(refused), [a for a, x in zip(bad, refused) if not x])
    src = WF_PARALLEL.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_of = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(node): fn_of[id(sub)] = node.name
    git_literals = [fn_of.get(id(n)) for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == "git"]
    check("K9 the string 'git' appears only inside the helper", git_literals == ["git"], git_literals)
    subproc = sorted({fn_of.get(id(n)) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and
                      isinstance(n.func.value, ast.Name) and n.func.value.id == "subprocess"})
    check("K9 subprocess is used only by the helper, checks, spawns and process kill", subproc == ["git", "kill_pid", "launch", "run_shell", "spawn_supervisor"], subproc)
    check("no forbidden permission flags in source", "dangerously-skip-permissions" not in src and "bypassPermissions" not in src)


def t_hardening(cx):
    """PF-F10-F17, PF-F14, PF-N6, PF-N5."""
    good = {"id": "G", "objective": "o", "worker_class": "mechanical", "owned_paths": ["n"], "forbidden_paths": [], "acceptance": ["a"],
            "verify": ["true"], "risk": "R0"}
    badp = [{**good, "id": 5}, {**good, "owned_paths": []}, {**good, "verify": []}, {**good, "risk": "R2"}, {**good, "acceptance": "x"}, "str", None, 7]
    check("F10 validator keeps good, skips bad, never raises", wp.valid_followups({"new_followups": [good] + badp}) == ([good], len(badp)) and
          wp.valid_followups({"new_followups": "junk"}) == ([], 1) and wp.valid_followups([]) == ([], 0) and
          len(wp.valid_followups({"new_followups": [good] * 30})[0]) == 20)
    r = cx.repo("hard", fups=[("h1", ["h1"])])
    cx.set_beh(h1={"files": {"h1/f.txt": "z\n"}, "rawfups": [good] + badp})
    rc, s = cx.run(r, ["start", "--batch", str(cx.batch_file("hard.json", [("h1", ["h1"], "R1")]))])
    check("hardening: start", rc == 0, s)
    s = cx.settle(r)
    check("hardening: integrated", statuses(s).get(cid("h1")) == "integrated", s)
    rc, a = cx.run(r, ["apply"])
    f = cx.fups(r)
    check("F10 apply copies only valid follow-ups and reports skipped", rc == 0 and a.get("skipped_followups") == {cid("h1"): len(badp)} and
          cid("h1") + "/G" in f and len(f) == 2 and f["h1"]["status"] == "pass", (rc, a, list(f)))
    # F14: a corrupt registry is an error for status/wait; a missing one is not.
    cj = cx.root(r) / "children.json"
    good_text = cj.read_text(encoding="utf-8")
    cj.write_text("{not json", encoding="utf-8")
    for cmd in (["status"], ["wait", "--timeout", "1"]):
        rc, o = cx.run(r, cmd)
        check(f"F14 {cmd[0]} exits 1 with an error on a corrupt registry", rc == 1 and "unreadable state file" in str(o.get("error")), (rc, o))
    cj.unlink()
    rc, o = cx.run(r, ["status"])
    check("F14 a missing registry behaves as before", rc == 0 and o.get("settled") is True and o.get("children") == [], (rc, o))
    cj.write_text(good_text, encoding="utf-8")
    check("F14 read_json: missing returns default", wp.read_json(str(cx.tmp / "nope.json"), 5) == 5)
    # N6: whitespace-only file names are kept.
    r2 = cx.repo("ws")
    base = cx.git(r2, "rev-parse", "HEAD")
    try:
        (r2 / " ").write_text("x", encoding="utf-8")
        ok = True
    except OSError:
        ok = False
    if ok:
        cx.git(r2, "add", "-A"); cx.git(r2, "commit", "-q", "-m", "ws")
        ok = cx.git(r2, "diff", "--name-only", "-z", base + "..HEAD").strip("\0") == " "
    if ok:
        check("N6 changed_files keeps a whitespace-only name", wp.changed_files(base, cx.git(r2, "rev-parse", "HEAD"), r2) == [" "])
    # N5: restore/commit only in the integration worktree, only the exact forms.
    r3 = cx.repo("n5")
    root = cx.root(r3); root.mkdir(parents=True, exist_ok=True)
    iw = cx.tmp / "n5-iw"
    cx.git(r3, "worktree", "add", "-q", "--detach", str(iw))
    (root / "children.json").write_text(json.dumps({"run_id": "x", "integration_worktree": str(iw), "children": []}), encoding="utf-8")
    code = ("import sys; sys.path.insert(0, %r)\nimport wf_parallel as wp\nout = []\n"
            "R = ['restore', '--source=HEAD', '--staged', '--worktree', '--', '.']\n"
            "for a, d in ((R, %r), (R, %r), (['restore', '--source=HEAD', '--', '.'], %r), (['restore', '--source=HEAD', '--staged', '--worktree', '--', 'x'], %r),\n"
            "             (['commit', '-q', '-m', 'm'], %r), (['commit', '-q', '-m', 'm', '--amend'], %r), (['commit', '-q', '-a', '-m', 'm'], %r)):\n"
            "    try: wp.git(a, d, check=False); out.append('ok')\n"
            "    except wp.GitRefused: out.append('refused')\n"
            "print(','.join(out))" % (str(SCRIPTS), str(iw), str(r3), str(iw), str(iw), str(r3), str(iw), str(iw)))
    p = subprocess.run([PY, "-B", "-c", code], capture_output=True, encoding="utf-8", cwd=str(r3), env=cx.env())
    check("N5 restore/commit: exact forms only, only in the integration worktree",
          p.stdout.strip() == "ok,refused,refused,refused,refused,refused,refused", p.stdout + p.stderr)


def t_default_argv(cx):
    r = cx.repo("argv", fups=[("ar1", ["ar1"])])
    reg = {"checks": ["chk one"], "cap": 2}
    c = {"id": cid("ar1"), "followup_ids": ["ar1"], "owned_paths": ["ar1"]}
    old = os.environ.pop("WF_BUILD_CHILD_CMD", None)
    try:
        which = shutil.which
        shutil.which = lambda n: None
        try: wp.build_argv(reg, c, []); missing = False
        except FileNotFoundError as e: missing = "claude not found" in str(e)
        finally: shutil.which = which
        shutil.which = lambda n: "/x/claude"
        try: argv = wp.build_argv(reg, c, [{"id": "ar1"}])
        finally: shutil.which = which
    finally:
        if old is not None: os.environ["WF_BUILD_CHILD_CMD"] = old
    check("C7 missing claude is a launch error", missing)
    i = argv.index("--allowedTools")
    check("C7 default argv", argv[:2] == ["/x/claude", "-p"] and argv[2].startswith("/wf-build Offloaded follow-ups ar1") and argv[3:7] == ["--agent", "wf-build-orchestrator", "--permission-mode", "acceptEdits"]
          and argv[i + 1:i + 7] == ["Bash(git add:*)", "Bash(git commit:*)", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)",
                                    "Bash(python3 ~/.claude/skills/wf-build/scripts/wf_build.py:*)"] and argv[i + 7] == "Bash(chk one:*)" and
          argv[-3:] == ["--no-session-persistence", "--output-format", "json"], argv)
    check("C7 no dangerous permission modes", "bypassPermissions" not in argv and "--dangerously-skip-permissions" not in argv)


def t_relaunch_safety(cx):
    """A supervisor that died between creating a child's branch and recording its pid must not wedge the child."""
    r = cx.repo("relaunch")
    base = cx.git(r, "rev-parse", "HEAD")
    sd = cx.tmp / "relaunch-state"
    c = {"branch": "wf-build/child-rl", "worktree": str(cx.tmp / "relaunch-wt"), "base_sha": base, "state_dir": str(sd),
         "result_path": str(sd / "result.json")}
    wp.prepare_worktree(str(r), c)
    check("relaunch: first prepare creates the worktree at base", cx.git(Path(c["worktree"]), "rev-parse", "HEAD") == base)
    try: wp.prepare_worktree(str(r), c); ok = True
    except Exception as ex: ok = str(ex)
    check("relaunch: existing branch and worktree at base are reused", ok is True, ok)
    cx.git(r, "worktree", "remove", c["worktree"])
    try: wp.prepare_worktree(str(r), c); ok = True
    except Exception as ex: ok = str(ex)
    check("relaunch: existing branch without a worktree is re-added", ok is True and cx.git(Path(c["worktree"]), "rev-parse", "HEAD") == base, ok)
    (Path(c["worktree"]) / "n.txt").write_text("n", encoding="utf-8")
    cx.git(Path(c["worktree"]), "add", "n.txt"); cx.git(Path(c["worktree"]), "commit", "-q", "-m", "n")
    cx.git(r, "worktree", "remove", c["worktree"])
    try: wp.prepare_worktree(str(r), c); ok = False
    except wp.Err: ok = True
    check("relaunch: a branch with commits is never relaunched over", ok)
    sd.mkdir(parents=True, exist_ok=True)
    check("adopt: no pid file means launch normally", wp.adopt(c) is None)
    wf_build.atomic_write_json(str(sd / "pid.json"), {"pid": os.getpid()})
    check("adopt: a live recorded pid is adopted as running", wp.adopt(c) == ("running", os.getpid()))
    dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
    wf_build.atomic_write_json(str(sd / "pid.json"), {"pid": dead.pid})
    check("adopt: a dead pid without a result launches normally", wp.adopt(c) is None)
    wf_build.atomic_write_json(c["result_path"], {"status": "green"})
    check("adopt: a dead pid with a result is adopted as done", wp.adopt(c) == ("done", None))


def t_review_gate(cx):
    """Review findings F1-F4 and F18: renames, check order, no-commit merges, pinned shas, ask rules."""
    settings = json.loads((SCRIPTS.parent.parent.parent / "settings.fragment.json").read_text(encoding="utf-8"))
    ask = settings["permissions"]["ask"]
    for sub in ("start", "approve", "abort"):
        check(f"F2 settings ask before wf_parallel.py {sub}", f"Bash(python3 ~/.claude/skills/wf-build/scripts/wf_parallel.py {sub}:*)" in ask, ask)
    r = cx.repo("gate", fups=[("rn", ["rn"]), ("rp", ["rp"]), ("ap", ["ap"]), ("dt", ["dt"]), ("ok", ["ok"]), ("cm", ["cm"])])
    cx.set_beh(rn={"mv": {"protected/keep.txt": "rn/keep.txt"}},
               rp={"mv": {"shared.txt": "rp/shared.txt"}},
               ap={"files": {"ap/f.txt": "z\n", "CLAUDE.md": "changed\n", "bad.flag": "x"}},
               dt={"files": {"dt/f.txt": "z\n", "dirty.flag": "x"}},
               ok={"files": {"ok/f.txt": "z\n"}},
               cm={"files": {"cm/f.txt": "z\n"}})
    items = [("rn", ["rn"], "R1"), ("rp", ["rp"], "R1"), ("ap", ["ap"], "R1"), ("dt", ["dt", "dirty.flag"], "R1"),
             ("ok", ["ok"], "R1"), ("cm", ["cm"], "R1")]
    rc, s = cx.run(r, ["start", "--batch", str(cx.batch_file("gate.json", items))])
    check("gate: start", rc == 0, s)
    s = cx.settle(r)
    st = statuses(s)
    reg = cx.reg(r)
    by = {c["followup_ids"][0]: c for c in reg["children"]}
    check("F1 a rename out of a protected path needs approval", by["rn"]["status"] == "needs_approval" and "protected/keep.txt" in by["rn"]["files"], by["rn"])
    check("F1 a rename out of an unowned path needs approval", by["rp"]["status"] == "needs_approval" and "shared.txt" in by["rp"]["files"], by["rp"])
    check("F3 floor: CLAUDE.md is always protected", by["ap"]["status"] == "needs_approval" and "CLAUDE.md" in by["ap"]["reason"], by["ap"])
    check("F3 checks do not run before approval (its failing check did not make it needs_user)", by["ap"]["status"] == "needs_approval", by["ap"])
    check("F4 a check that dirties tracked files fails the merge", by["dt"]["status"] == "needs_user" and "modified tracked files" in by["dt"]["reason"], by["dt"])
    iw = reg["integration_worktree"]
    check("F4 the failed merge left the integration worktree clean", cx.git(Path(iw), "status", "--porcelain", "--untracked-files=no") == "", cx.git(Path(iw), "status", "--porcelain"))
    check("F4 the failed child's commits never reached the integration branch", not exists_in(iw, "dt/f.txt"))
    check("F4 nothing marked the integration worktree broken", not reg.get("integration_broken"), reg.get("integration_broken"))
    check("F4 other children still integrate", by["ok"]["status"] == "integrated" and by["cm"]["status"] == "integrated", st)
    check("F18 evaluated sha is recorded", all(by[k].get("eval_sha") for k in ("rn", "ok")))
    log = cx.git(Path(iw), "log", "--format=%P", "-1")
    check("F18 integration merges the evaluated sha", by["cm"]["eval_sha"] in log.split() or by["ok"]["eval_sha"] in log.split(), log)
    # The branch moves after evaluation: apply --child must refuse.
    wt = Path(by["rn"]["worktree"])
    (wt / "rn" / "later.txt").write_text("later", encoding="utf-8")
    cx.git(wt, "add", "-A"); cx.git(wt, "commit", "-q", "-m", "later")
    rc, a = cx.run(r, ["approve", by["rn"]["id"]])
    check("F18 apply --child refuses a branch that moved since evaluation", rc != 0 and "moved" in a.get("error", ""), a)
    # Approved child with failing checks: checks run only now, and it becomes needs_user.
    rc, a = cx.run(r, ["approve", by["ap"]["id"]])
    check("F3 checks run after approval and block a failing child", rc != 0 and cx.reg(r)["children"][[c["id"] for c in reg["children"]].index(by["ap"]["id"])]["status"] == "needs_user", a)
    rc, a = cx.run(r, ["apply"])
    check("gate: apply brings in only the integrated children", rc == 0 and sorted(a.get("applied", [])) == sorted([by["ok"]["id"], by["cm"]["id"]])
          and exists_in(r, "ok/f.txt") and not exists_in(r, "dt/f.txt") and not exists_in(r, "ap/f.txt") and exists_in(r, "protected/keep.txt"), a)


def t_recovery(cx):
    """N1, N4, N2: crash leftovers in the integration worktree are cleaned, already-merged shas are not re-merged,
    and approval cannot be spelled around."""
    for argv in (["apply", "--child", "c1"], ["apply", "--child=c1"], ["apply", "--ch", "c1"], ["appr", "c1"]):
        p = subprocess.run([PY, "-B", str(WF_PARALLEL), *argv], capture_output=True, encoding="utf-8", cwd=str(cx.tmp), env=cx.env())
        check(f"N2 {' '.join(argv)!r} is rejected, not treated as plain apply or approve", p.returncode != 0 and "exited with code 2" in p.stdout, p.stdout + p.stderr)
    r = cx.repo("recover", fups=[("ra", ["ra"]), ("rb", ["rb"])])
    cx.set_beh(ra={"files": {"ra/f.txt": "z\n"}}, rb={"files": {"rb/f.txt": "z\n"}, "sleep": 4})
    rc, s = cx.run(r, ["start", "--batch", str(cx.batch_file("rec.json", [("ra", ["ra"], "R1"), ("rb", ["rb"], "R1")]))])
    check("recovery: start", rc == 0, s)
    reg = poll(lambda: (lambda g: g if g and {c["followup_ids"][0]: c for c in g["children"]}["ra"]["status"] == "integrated" else None)(cx.reg(r)), 60)
    check("recovery: first child integrated", reg is not None)
    if reg is None: return
    iw = Path(reg["integration_worktree"])
    check("recovery: integration_broken starts as null", "integration_broken" in reg and not reg["integration_broken"], reg.get("integration_broken"))
    # Simulate a process that died mid-merge: a pending no-commit merge plus a dirtied tracked file.
    ra = {c["followup_ids"][0]: c for c in reg["children"]}["ra"]
    (iw / "shared.txt").write_text("crash leftover\n", encoding="utf-8")
    s = cx.settle(r)
    reg = cx.reg(r)
    rb = {c["followup_ids"][0]: c for c in reg["children"]}["rb"]
    check("N1 a crash leftover in the integration worktree is cleaned, not fatal", rb["status"] == "integrated" and not reg.get("integration_broken"), (rb, reg.get("integration_broken")))
    check("N1 the leftover change did not reach the integration branch", cx.git(iw, "show", "HEAD:shared.txt") == "l1\nl2\nl3")
    # N4: merging an sha that is already in the integration branch is a no-op success.
    p = subprocess.run([PY, "-B", "-c", "import sys; sys.path.insert(0, %r)\nimport wf_parallel as wp, json\n"
                        "reg = wp.read_reg(); c = [c for c in reg['children'] if c['followup_ids'] == ['ra']][0]\n"
                        "print(json.dumps(wp.merge_into_integration(reg, c, c['eval_sha'])))" % str(SCRIPTS)],
                       capture_output=True, encoding="utf-8", cwd=str(r), env=cx.env())
    out = json.loads(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 and p.stdout.strip() else None
    check("N4 re-merging an already merged sha succeeds without a new commit", out is not None and out[0] is True and out[2] == cx.git(iw, "rev-parse", "HEAD"), p.stdout + p.stderr)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="wf-build-par-")).resolve()
    cx = Ctx(tmp)
    t0 = time.time()
    try:
        for fn in (t_git_helper, t_hardening, t_default_argv, t_disabled, t_propose_and_offload, t_cap, t_bad_children, t_pairs, t_approval,
                   t_exit_without_result, t_supervisor_death, t_relaunch_safety, t_review_gate, t_recovery, t_abort):
            t1 = time.time()
            try: fn(cx)
            except Exception as ex:
                import traceback
                failures.append(f"{fn.__name__} crashed: {ex}\n{traceback.format_exc()}")
            finally:
                cx.cleanup()
                print(f"  {fn.__name__}: {time.time() - t1:.1f}s", flush=True)
    finally:
        time.sleep(0.5)
        rmtree(tmp)
    for f in failures:
        print(f"FAIL {f}")
    print(f"wf-build parallel test: {passed} passed, {len(failures)} failed ({time.time() - t0:.0f}s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
