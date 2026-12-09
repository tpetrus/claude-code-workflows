#!/usr/bin/env python3
"""Start Claude Code in a workflow: claude --workflow <name> [workflow options] [claude args]

Installed to ~/.claude/scripts/claude-workflow.py by claude-code-workflows' install.py.
The shell integration (install.py --shell) makes `claude --workflow ...` call this script; every
other `claude` call goes straight to Claude Code. Without it, run this script directly:

    python3 ~/.claude/scripts/claude-workflow.py <name> [args]
    python3 ~/.claude/scripts/claude-workflow.py            (lists installed workflows)
    CLAUDE_WORKFLOW_DRY_RUN=1 ...                          (print the command instead of running it)

Each installed workflow has ~/.claude/<name>/workflow.json. Its "launch" entry says how to start it:
  {"agent": "<name>-orchestrator"}                 runs: claude --agent <name>-orchestrator [args]
  {"windows": "<ps1>", "posix": "<sh>"}            runs the workflow's own launcher script [args]
An agent launch may also have "flags": {"--x": {"args": [...], "env": {...}}}. When the user gives --x, it is replaced
by those arguments ({home} is the Claude config folder) and the environment variables are set for that session only.
Standard library only.
"""
import json, os, shutil, signal, subprocess, sys

# A declared flag owns these Claude options, so the user's own use of one alongside it is refused.
FLAG_CONFLICTS = ("--settings", "--append-system-prompt", "--append-system-prompt-file", "--permission-mode")


def config_dir():
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")


def installed(home):
    found = {}
    if os.path.isdir(home):
        for name in sorted(os.listdir(home)):
            path = os.path.join(home, name, "workflow.json")
            if os.path.isfile(path):
                try:
                    with open(path, encoding="utf-8") as f:
                        found[name] = json.load(f)
                except (OSError, ValueError):
                    pass
    return found


def show_list(home, out=sys.stdout):
    flows = installed(home)
    if not flows:
        print(f"No workflows are installed in {home}.", file=out)
        return
    print("Installed workflows (start one with: claude --workflow <name>):", file=out)
    for name, meta in flows.items():
        print(f"  {name:<20} {meta.get('summary', '')}", file=out)


def split_args(argv):
    """Return (workflow name or None, remaining args). Accepts '--workflow NAME', '--workflow=NAME' or a bare NAME first."""
    rest, name, i = [], None, 0
    while i < len(argv):
        a = argv[i]
        if name is None and a == "--workflow":
            if i + 1 < len(argv) and not argv[i + 1].startswith("-"):
                name = argv[i + 1]
                i += 2
                continue
            i += 1
            continue
        if name is None and a.startswith("--workflow="):
            name = a.split("=", 1)[1] or None
        else:
            rest.append(a)
        i += 1
    if name is None and rest and not rest[0].startswith("-") and "--workflow" not in argv:
        name, rest = rest[0], rest[1:]
    return name, rest


def find_powershell():
    for exe in ("pwsh", "powershell"):
        path = shutil.which(exe)
        if path:
            return path
    return None


def take_flags(home, meta, rest):
    """Return (extra args, env, remaining args) for the flags declared in workflow.json that the user gave before any '--'."""
    launch = meta.get("launch") or {}
    flags = launch.get("flags") or {} if "agent" in launch else {}
    end = rest.index("--") if "--" in rest else len(rest)
    given = [a for a in flags if a in rest[:end]]
    if not given:
        return [], {}, rest
    remaining = [a for a in rest[:end] if a not in flags]
    for a in remaining:
        if a.split("=", 1)[0] in FLAG_CONFLICTS:
            sys.exit(f"claude-workflow: {given[0]} sets its own {', '.join(FLAG_CONFLICTS[:2])} and permissions, "
                     f"so it cannot be combined with {a.split('=', 1)[0]}.")
    args, env = [], {}
    for a in given:
        args += [x.replace("{home}", home.replace("\\", "/")) for x in flags[a].get("args", [])]
        env.update(flags[a].get("env", {}))
    return args, env, remaining + rest[end:]


def command_for(home, meta, rest, extra=()):
    launch = meta.get("launch") or {}
    claude = shutil.which("claude")
    if "agent" in launch:
        if not claude:
            sys.exit("claude-workflow: 'claude' was not found on PATH. Install Claude Code and start a new shell.")
        return [claude, "--agent", launch["agent"], *extra, *rest]
    if os.name == "nt" and "windows" in launch:
        ps = find_powershell()
        if not ps:
            sys.exit("claude-workflow: PowerShell was not found on PATH.")
        return [ps, "-NoProfile", "-File", os.path.join(home, *launch["windows"].split("/")), *rest]
    if os.name != "nt" and "posix" in launch:
        bash = shutil.which("bash") or "/bin/bash"
        return [bash, os.path.join(home, *launch["posix"].split("/")), *rest]
    sys.exit(f"claude-workflow: workflow '{meta.get('name')}' has no launcher for this platform.")


def main(argv):
    home = config_dir()
    name, rest = split_args(argv)
    if name in (None, "list"):
        if any(a in ("-h", "--help") for a in rest):
            print(__doc__)
        show_list(home)
        return 0
    flows = installed(home)
    if name not in flows:
        print(f"claude-workflow: no workflow named '{name}' is installed in {home}.", file=sys.stderr)
        show_list(home, sys.stderr)
        return 2
    extra, env, rest = take_flags(home, flows[name], rest)
    cmd = command_for(home, flows[name], rest, extra)
    if os.environ.get("CLAUDE_WORKFLOW_DRY_RUN") == "1":
        print(json.dumps(cmd))
        return 0
    for meta in flows.values():  # a flag's variables never leak in from an enclosing session
        for flag in ((meta.get("launch") or {}).get("flags") or {}).values():
            for key in flag.get("env", {}):
                os.environ.pop(key, None)
    os.environ.update(env)
    if os.name != "nt":
        os.execv(cmd[0], cmd)
    # Windows: let Claude Code handle Ctrl+C itself instead of this wrapper dying underneath it.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    return subprocess.call(cmd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
