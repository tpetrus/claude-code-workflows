"""Tests for `claude --workflow wf-build --auto`: python3 tests/launch_test.py (from anywhere). Standard library only; not
installed. Runs the launcher in process against a throwaway config folder; Claude Code itself is never started."""
import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path

sys.dont_write_bytecode = True
WF = Path(__file__).resolve().parent.parent
SCRIPTS = WF / "payload" / "skills" / "wf-build" / "scripts"
failures, passed = [], 0


def check(name, condition, detail=""):
    global passed
    if condition:
        passed += 1
    else:
        failures.append(f"{name}{': ' + str(detail) if detail else ''}")


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    launcher = load(WF.parent.parent / "launcher" / "claude-workflow.py", "claude_workflow")
    with tempfile.TemporaryDirectory(prefix="wf-build-launch-") as tmp:
        os.makedirs(os.path.join(tmp, "wf-build"))
        shutil.copy(WF / "workflow.json", os.path.join(tmp, "wf-build"))
        os.makedirs(os.path.join(tmp, "wf-other"))
        Path(tmp, "wf-other", "workflow.json").write_text(json.dumps({"name": "wf-other", "launch": {"agent": "wf-other-orchestrator"}}))
        os.environ["CLAUDE_CONFIG_DIR"] = tmp
        launcher.shutil.which = lambda exe: "CLAUDE" if exe == "claude" else None
        ran = []

        def fake_exec(path, cmd):
            ran.append((cmd, os.environ.get("WF_BUILD_AUTO")))

        def fake_call(cmd):
            fake_exec(None, cmd)
            return 0

        launcher.os.execv, launcher.subprocess.call = fake_exec, fake_call
        launcher.signal.signal = lambda *a: None

        def run(*args, inherited=None):
            """(command, WF_BUILD_AUTO seen by Claude), or the error text."""
            os.environ.pop("CLAUDE_WORKFLOW_DRY_RUN", None)
            os.environ.pop("WF_BUILD_AUTO", None)
            if inherited:
                os.environ["WF_BUILD_AUTO"] = inherited
            ran.clear()
            try:
                # POSIX falls through a faked execv to subprocess.call; the first record is the launch.
                launcher.main(list(args))
            except SystemExit as e:
                return str(e)
            return ran[0]

        base = ["CLAUDE", "--agent", "wf-build-orchestrator"]
        auto = base + ["--settings", tmp.replace("\\", "/") + "/wf-build/auto-settings.json", "--append-system-prompt", "wf-build auto mode is ON"]
        check("plain launch is unchanged", run("--workflow", "wf-build") == (base, None))
        check("plain arguments are unchanged", run("--workflow", "wf-build", "--model", "opus", "--settings", "x") ==
              (base + ["--model", "opus", "--settings", "x"], None))
        check("an inherited variable is removed", run("--workflow", "wf-build", inherited="1") == (base, None))
        check("another workflow drops it too", run("--workflow", "wf-other", inherited="1") == (["CLAUDE", "--agent", "wf-other-orchestrator"], None))
        check("another workflow does not know the flag", run("--workflow", "wf-other", "--auto") ==
              (["CLAUDE", "--agent", "wf-other-orchestrator", "--auto"], None))
        check("--auto", run("--workflow", "wf-build", "--auto") == (auto, "1"), ran)
        check("--auto with the bare name", run("wf-build", "--auto") == (auto, "1"))
        check("--auto keeps other arguments in order", run("--workflow", "wf-build", "--model", "opus", "--auto", "-c", "hello") ==
              (auto + ["--model", "opus", "-c", "hello"], "1"))
        check("--auto after -- is text", run("--workflow", "wf-build", "--", "--auto") == (base + ["--", "--auto"], None))
        check("--auto before --", run("--workflow", "wf-build", "--auto", "--", "--auto", "--settings") == (auto + ["--", "--auto", "--settings"], "1"))
        for clash in (["--settings", "x"], ["--settings=x"], ["--append-system-prompt", "x"], ["--permission-mode", "plan"], ["--permission-mode=plan"]):
            r = run("--workflow", "wf-build", "--auto", *clash)
            check(f"--auto refuses {clash}", isinstance(r, str) and "cannot be combined" in r and not ran, r)
        os.environ["CLAUDE_WORKFLOW_DRY_RUN"] = "1"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            launcher.main(["--workflow", "wf-build", "--auto"])
        check("dry run prints the command", json.loads(out.getvalue()) == auto, out.getvalue())

        # Child runs never inherit auto mode.
        code = ("import sys; sys.dont_write_bytecode=True; sys.path.insert(0, sys.argv[1]); import wf_parallel; "
                "e = wf_parallel.child_env({'state_dir': 'x', 'id': 'c1'}); print('WF_BUILD_AUTO' in e, e['WF_BUILD_CHILD'])")
        env = {**os.environ, "WF_BUILD_AUTO": "1", "WF_BUILD_STATE_DIR": tmp}
        p = subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8")
        check("children run without auto mode", p.stdout.split() == ["False", "1"], p.stdout + p.stderr)

    for f in failures:
        print(f"FAIL {f}")
    print(f"wf-build launch test: {passed} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
