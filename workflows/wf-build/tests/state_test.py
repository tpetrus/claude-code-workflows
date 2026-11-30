"""State test for wf-build (locking, per-run state dirs, child-result): python3 tests/state_test.py (from anywhere).
Standard library only; not installed. Runs the source wf_build.py with the current interpreter, with HOME pointed at
a throwaway folder and inside a throwaway git repository. Exit 0 when every check passes, 1 otherwise."""
import json, os, subprocess, sys, tempfile, time
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "payload" / "skills" / "wf-build" / "scripts"
WF_BUILD = SCRIPTS / "wf_build.py"
failures, passed = [], 0


def check(name, condition, detail=""):
    global passed
    if condition: passed += 1
    else: failures.append(f"{name}{': ' + detail if detail else ''}")


def packet(i, **kw):
    return json.dumps({"id": i, "objective": "x", "worker_class": "mechanical", "owned_paths": ["a"], "forbidden_paths": [],
                       "acceptance": ["y"], "verify": ["true"], "risk": "R0", **kw})


def main():
    with tempfile.TemporaryDirectory(prefix="wf-build-state-") as tmp:
        tmp = Path(tmp).resolve()
        home, repo = tmp / "home", tmp / "repo"
        home.mkdir(); repo.mkdir()
        base = {k: v for k, v in os.environ.items() if not k.startswith("WF_BUILD_")}
        env = {**base, "HOME": str(home), "USERPROFILE": str(home)}
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "init", "-q"], cwd=repo, env=env, check=True)
        (repo / "f.txt").write_text("x", encoding="utf-8")
        subprocess.run(git + ["add", "."], cwd=repo, env=env, check=True)
        subprocess.run(git + ["commit", "-q", "-m", "init"], cwd=repo, env=env, check=True)
        state = home / ".claude" / "wf-build" / "state"

        def run(args, cwd=repo, extra=None, wait=True):
            e = {**env, **(extra or {})}
            cmd = [sys.executable, "-B", str(WF_BUILD), *args]
            if not wait: return subprocess.Popen(cmd, cwd=cwd, env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
            p = subprocess.run(cmd, cwd=cwd, env=e, capture_output=True, encoding="utf-8")
            return p.returncode, p.stdout, p.stderr

        def py(code, extra=None, **kw):
            e = {**env, **(extra or {})}
            return subprocess.run([sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n" + code],
                                  env=e, capture_output=True, encoding="utf-8", **kw)

        # 1. concurrency
        sd1 = tmp / "sd1"
        procs = []
        for w in range(8):
            procs.append(subprocess.Popen([sys.executable, "-B", "-c", (
                "import sys,subprocess,json\n"
                f"for i in range(15):\n"
                f"  r=subprocess.run([sys.executable,'-B',{str(WF_BUILD)!r},'followup-add','--json',json.dumps({json.loads(packet('x'))!r}|{{'id':'w{w}-%d'%i}})],capture_output=True,text=True)\n"
                "  if r.returncode: print(r.stderr); sys.exit(1)\n"), ], env={**env, "WF_BUILD_STATE_DIR": str(sd1)},
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8"))
        outs = [(q.communicate()[0], q.returncode) for q in procs]
        check("concurrent followup-add workers succeed", all(rc == 0 for _, rc in outs), str(outs))
        try:
            items = json.loads((sd1 / "followups.json").read_text(encoding="utf-8"))["items"]
        except Exception as ex:
            items = []; check("followups.json is valid JSON", False, str(ex))
        check("all 120 concurrent follow-ups present", len({q["id"] for q in items}) == 120, str(len(items)))
        probe1 = f"import wf_build\nwith wf_build.file_lock({str(sd1 / 'followups.json')!r}, timeout=1): print('got')\n"
        r = py(probe1)
        check("no lock is left held after the workers exit", r.returncode == 0 and "got" in r.stdout, r.stdout + r.stderr)
        counter = tmp / "children-like.json"
        code = ("import wf_build,sys\n"
                f"for i in range(25): wf_build.locked_update({str(counter)!r}, lambda d: d.__setitem__('n', d['n']+1), {{'n':0}})\n")
        cp = [subprocess.Popen([sys.executable, "-B", "-c", f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n" + code], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") for _ in range(4)]
        errs = [q.communicate()[1] for q in cp]
        check("concurrent locked_update workers succeed", all(q.returncode == 0 for q in cp), str(errs))
        check("locked_update counter is exact", json.loads(counter.read_text(encoding="utf-8")) == {"n": 100})

        # 2. crashed and live holders (kernel locks: never stale, never stolen)
        sd2 = tmp / "sd2"; sd2.mkdir()
        dead = subprocess.Popen([sys.executable, "-c", "pass"]); dead.wait()
        (sd2 / "followups.json.lock").write_text(json.dumps({"pid": dead.pid, "time": time.time()}), encoding="utf-8")
        code, _, err = run(["followup-add", "--json", packet("S1")], extra={"WF_BUILD_STATE_DIR": str(sd2)})
        check("a leftover lock file from a dead process does not block", code == 0, err)
        target = str(sd2 / "followups.json")
        probe = f"import wf_build\nwith wf_build.file_lock({target!r}, timeout=1): print('got')\n"
        holder = subprocess.Popen([sys.executable, "-B", "-c", f"import sys,time; sys.path.insert(0, {str(SCRIPTS)!r})\nimport wf_build\n"
                                   f"with wf_build.file_lock({target!r}):\n print('held', flush=True); time.sleep(60)\n"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        check("holder acquired the lock", holder.stdout.readline().strip() == "held")
        r = py(probe)
        check("a live holder's lock is never taken", r.returncode != 0 and "got" not in r.stdout and "Timed out" in r.stderr, r.stdout + r.stderr)
        r = py(probe.replace("timeout=1", "timeout=1, stale=0"))
        check("a live holder's lock is not taken even with stale=0", r.returncode != 0 and "got" not in r.stdout, r.stdout + r.stderr)
        holder.kill(); holder.communicate()
        r = py(probe.replace("timeout=1", "timeout=10"))
        check("a killed holder's lock is released by the OS", r.returncode == 0 and "got" in r.stdout, r.stdout + r.stderr)

        # 3. pid_alive
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        r = py(f"import os, wf_build as w\nprint(w.pid_alive(os.getpid()), w.pid_alive({dead.pid}), w.pid_alive(None), w.pid_alive(0), w.pid_alive(-1), w.pid_alive({sleeper.pid}))")
        check("pid_alive results", r.stdout.split() == ["True", "False", "False", "False", "False", "True"], r.stdout + r.stderr)
        check("pid_alive did not kill a live process", sleeper.poll() is None)
        sleeper.kill(); sleeper.wait()

        # 4. isolation
        sd4 = tmp / "sd4"
        xenv = {"WF_BUILD_STATE_DIR": str(sd4)}
        check("init with state dir", run(["init", "--title", "T"], extra=xenv)[0] == 0)
        check("followup-add with state dir", run(["followup-add", "--json", packet("I1")], extra=xenv)[0] == 0)
        check("state dir receives state", (sd4 / "current-task.json").is_file() and (sd4 / "followups.json").is_file())
        check("default state dir untouched", not state.exists())
        wt = tmp / "wt"
        subprocess.run(git + ["worktree", "add", "-q", "-b", "side", str(wt)], cwd=repo, env=env, check=True)
        code, out, _ = run(["followup-ready"], cwd=wt, extra=xenv)
        check("worktree with env resolves to the state dir", code == 0 and [q["id"] for q in json.loads(out)] == ["I1"], out)
        check("worktree with env did not write the default dir", not state.exists())
        check("worktree without env writes the parent repo's state dir", run(["followup-add", "--json", packet("P1")], cwd=wt)[0] == 0)
        check("worktree and parent repo share a state dir", run(["followup-ready"], cwd=repo)[1].count('"P1"') == 1)
        check("only one default state dir", len(list(state.iterdir())) == 1, str(list(state.iterdir())))
        r = py("import wf_build; print(wf_build.ROOT)", extra={"WF_BUILD_STATE_DIR": "~/rel/../sdx"})
        check("state dir gets expanduser and abspath", Path(r.stdout.strip()) == (home / "sdx").resolve() or Path(r.stdout.strip()) == home / "sdx", r.stdout + r.stderr)
        r = py("import wf_build\nprint(wf_build.CUR, wf_build.FUP, wf_build.CHILDREN)", extra=xenv)
        check("CUR FUP CHILDREN globals", r.stdout.split() == [str(sd4 / n) for n in ("current-task.json", "followups.json", "children.json")], r.stdout + r.stderr)
        sd_imp = tmp / "sd-imp"
        py("import wf_build", extra={"WF_BUILD_STATE_DIR": str(sd_imp)})
        check("import has no side effects", not sd_imp.exists())

        # 5. child guard
        code, _, err = run(["status"], extra={"WF_BUILD_CHILD": "1"})
        check("WF_BUILD_CHILD without state dir exits 2", code == 2 and err.strip() != "", f"{code} {err}")
        code, _, err = run(["status"], extra={"WF_BUILD_CHILD": "1", "WF_BUILD_STATE_DIR": ""})
        check("WF_BUILD_CHILD with empty state dir exits 2", code == 2, f"{code} {err}")
        r = py("import wf_build", extra={"WF_BUILD_CHILD": "1"})
        check("import as a child without state dir exits 2", r.returncode == 2, f"{r.returncode} {r.stderr}")
        code, _, err = run(["status"], extra={"WF_BUILD_CHILD": "1", **xenv})
        check("WF_BUILD_CHILD with state dir works", code == 0, err)

        # 6. child-result
        sd6 = tmp / "sd6"
        cenv = {"WF_BUILD_CHILD": "1", "WF_BUILD_STATE_DIR": str(sd6)}
        check("child followup-add", run(["followup-add", "--json", packet("N1")], extra=cenv)[0] == 0)
        check("child followup-add 2", run(["followup-add", "--json", packet("N2")], extra=cenv)[0] == 0)
        run(["followup-result", "--id", "N2", "--status", "pass"], extra=cenv)
        code, _, err = run(["child-result", "--status", "green", "--summary", "all good"], extra=cenv)
        check("child-result succeeds in a child", code == 0, err)
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env, text=True).strip()
        try: res = json.loads((sd6 / "result.json").read_text(encoding="utf-8"))
        except Exception as ex: res = {}; check("result.json is valid JSON", False, str(ex))
        check("result.json fields", res.get("status") == "green" and res.get("summary") == "all good" and res.get("head_sha") == head, str(res))
        check("result.json carries pending follow-ups only", [q["id"] for q in res.get("new_followups", [])] == ["N1"], str(res))
        code, _, _ = run(["child-result", "--status", "red", "--summary", "x"], cwd=tmp, extra=cenv)
        res = json.loads((sd6 / "result.json").read_text(encoding="utf-8"))
        check("head_sha is null outside a git repo", code == 0 and res["head_sha"] is None and res["status"] == "red", str(res))
        code, _, _ = run(["child-result", "--status", "green", "--summary", "x"], extra=xenv)
        check("child-result is refused when not a child", code == 2)
        check("child-result rejects a bad status", run(["child-result", "--status", "bogus", "--summary", "x"], extra=cenv)[0] != 0)

        # 7. retention
        sd7 = tmp / "sd7"; renv = {"WF_BUILD_STATE_DIR": str(sd7)}
        check("add E1", run(["followup-add", "--json", packet("E1")], extra=renv)[0] == 0)
        check("add O1", run(["followup-add", "--json", packet("O1")], extra=renv)[0] == 0)
        check("add B1", run(["followup-add", "--json", packet("B1")], extra=renv)[0] == 0)
        check("add R1", run(["followup-add", "--json", packet("R1")], extra=renv)[0] == 0)
        check("result ejected", run(["followup-result", "--id", "E1", "--status", "ejected"], extra=renv)[0] == 0)
        code, _, err = run(["followup-result", "--id", "O1", "--status", "offloaded"], extra=renv)
        check("followup-result accepts offloaded", code == 0, err)
        run(["followup-result", "--id", "B1", "--status", "blocked"], extra=renv)
        for i in range(25):
            run(["followup-add", "--json", packet(f"D{i}")], extra=renv)
            run(["followup-result", "--id", f"D{i}", "--status", "pass"], extra=renv)
        items = json.loads((sd7 / "followups.json").read_text(encoding="utf-8"))["items"]
        by = {q["id"]: q["status"] for q in items}
        check("ejected, offloaded and blocked survive pruning", by.get("E1") == "ejected" and by.get("O1") == "offloaded" and by.get("B1") == "blocked", str(by))
        check("only the latest 20 resolved items are kept", sum(1 for q in items if q["status"] == "pass") == 20, str(by))
        code, out, _ = run(["followup-ready"], extra=renv)
        check("followup-ready lists only pending", code == 0 and [q["id"] for q in json.loads(out)] == ["R1"], out)
        check("followup-result rejects an unknown status", run(["followup-result", "--id", "R1", "--status", "bogus"], extra=renv)[0] != 0)

    for f in failures:
        print(f"FAIL {f}")
    print(f"wf-build state test: {passed} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
