#!/usr/bin/env python3
"""wf-build parallel child runs: propose / start / run / status / wait / apply / abort.

Implements docs/parallel-children.md (C1, C2, C6, C7, C8). Standard library only. Every subcommand prints exactly one
compact JSON object on stdout and exits 0, or prints {"error": msg} and exits 1."""
import argparse, contextlib, datetime, fnmatch, hashlib, json, os, shutil, subprocess, sys, time, uuid
from collections import namedtuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import wf_build
    IMPORT_ERROR = None
except SystemExit:
    wf_build = None
    IMPORT_ERROR = "wf_build refused to load (WF_BUILD_CHILD=1 requires WF_BUILD_STATE_DIR)"

# C8: the only git subcommands this script may run (None = any arguments), and the tokens it never passes.
GIT_ALLOWED = {"worktree": ("add", "remove", "prune"), "merge": None, "commit": None, "restore": None, "rev-parse": None,
               "rev-list": None, "status": None, "diff": None, "log": None, "branch": None, "symbolic-ref": None}
GIT_FORBIDDEN = frozenset({"--force", "-f", "-D", "--hard", "reset", "push", "pull", "fetch", "clean", "checkout"})

ACTIVE = ("queued", "running", "done")
# Always protected, whatever CLAUDE.md says: they define the checks, the agent setup and CI.
PROTECTED_FLOOR = ("CLAUDE.md", ".claude/**", ".github/**")
CHECK_TIMEOUT = 1800
DEFAULT_FUP = {"schema_version": 1, "privacy": "metadata-only; never store prompts/source/secrets/transcripts", "items": []}
GitResult = namedtuple("GitResult", "rc out err")


class Err(Exception):
    pass


class GitRefused(Exception):
    pass


class GitError(Exception):
    pass


def git(args, cwd, check=True):
    """The only place git runs. Enforces the C8 allowed set and refuses the forbidden tokens."""
    args = [str(a) for a in args]
    if not args or args[0] not in GIT_ALLOWED:
        raise GitRefused("git subcommand not allowed: " + (args[0] if args else ""))
    sub = GIT_ALLOWED[args[0]]
    if sub is not None and (len(args) < 2 or args[1] not in sub):
        raise GitRefused("git " + args[0] + " form not allowed: " + " ".join(args[1:2]))
    if args[0] in ("restore", "commit"):  # N5: only the two exact forms, only in the integration worktree
        if args[0] == "restore" and args != ["restore", "--source=HEAD", "--staged", "--worktree", "--", "."]:
            raise GitRefused("git restore form not allowed")
        if args[0] == "commit" and not (len(args) == 4 and args[:3] == ["commit", "-q", "-m"]):
            raise GitRefused("git commit form not allowed")
        reg = read_reg()
        iw = reg.get("integration_worktree") if reg else None
        if not iw or os.path.normcase(os.path.abspath(str(cwd))) != os.path.normcase(os.path.abspath(iw)):
            raise GitRefused("git %s is only allowed in the integration worktree" % args[0])
    for a in args:
        if a in GIT_FORBIDDEN or a.startswith("--force") or (a.startswith("-") and not a.startswith("--") and ("f" in a[1:] or "D" in a[1:])):
            raise GitRefused("git token not allowed: " + a)
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    p = subprocess.run(["git", "-c", "core.quotepath=false"] + args, cwd=cwd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=env)
    r = GitResult(p.returncode, p.stdout.strip(), p.stderr.strip())
    if check and r.rc:
        raise GitError("git " + " ".join(args) + " failed: " + (r.err or r.out))
    return r


def run_shell(cmd, cwd):
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=CHECK_TIMEOUT)
        return p.returncode
    except subprocess.TimeoutExpired:
        return -1


def run_checks(checks, cwd):
    """None when every check passes, else a reason naming the first failing command."""
    for cmd in checks:
        rc = run_shell(cmd, cwd)
        if rc:
            return "check failed (exit %s): %s" % (rc, cmd)
    return None


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# ---------- configuration ----------

def get_cap():
    path = os.environ.get("WF_BUILD_CONFIG") or os.path.join(os.path.expanduser("~"), ".claude", "wf-build", "routing.json")
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)["parallelism"]["children"]
    except Exception:
        return 0
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def _unquote(v):
    v = v.strip()
    return v[1:-1] if len(v) >= 2 and v[0] == v[-1] == '"' else v


def parse_wf_block(text):
    d, key, inside, indent = {}, None, False, 0
    for line in text.splitlines():
        if not inside:
            if line.strip() == "wf_build:":
                inside, indent = True, len(line) - len(line.lstrip())
            continue
        if not line.strip():
            continue
        if len(line) - len(line.lstrip()) <= indent:
            break
        s = line.strip()
        if s.startswith("- "):
            if isinstance(d.get(key), list):
                d[key].append(_unquote(s[2:]))
            continue
        k, sep, v = s.partition(":")
        if not sep:
            continue
        key = k.strip()
        d[key] = [] if v.strip() == "" else _unquote(v)
    return d


def read_block(top):
    try:
        with open(os.path.join(top, "CLAUDE.md"), encoding="utf-8") as f:
            return parse_wf_block(f.read())
    except OSError:
        return {}


def block_checks(block):
    out = []
    for k in ("affected", "unit"):
        v = block.get(k)
        if isinstance(v, str) and v.strip() and v.strip().lower() != "n/a" and v.strip() not in out:
            out.append(v.strip())
    return out


def toplevel():
    return os.path.normpath(git(["rev-parse", "--show-toplevel"], os.getcwd()).out)


def disabled_reason(block):
    if os.environ.get("WF_BUILD_CHILD") == "1":
        return "child session"
    if get_cap() == 0:
        return "parallelism.children is 0"
    if not block_checks(block):
        return "no checks in CLAUDE.md wf_build block"
    return None


# ---------- state ----------

def read_json(path, default):
    for i in range(10):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default
        except (OSError, ValueError):
            time.sleep(0.05)
    raise Err("unreadable state file: %s" % path)


def read_reg():
    d = read_json(wf_build.CHILDREN, None)
    return d if isinstance(d, dict) and d.get("run_id") else None


def upd(fn):
    return wf_build.locked_update(wf_build.CHILDREN, fn, {})


def child_of(reg, cid):
    return next((c for c in reg["children"] if c["id"] == cid), None)


def set_child(cid, **kw):
    def fn(reg):
        c = child_of({"children": reg.get("children") or []}, cid)
        if c is not None:
            c.update(kw)
    upd(fn)


def fup_update(fn):
    def wrapped(f):
        r = fn(f)
        wf_build.prune_fup(f)
        return r
    return wf_build.locked_update(wf_build.FUP, wrapped, DEFAULT_FUP)


def block_followups(c, reason):
    def fn(f):
        for it in f["items"]:
            if it.get("id") in c["followup_ids"] and it.get("status") == "offloaded":
                it["status"], it["evidence"] = "blocked", reason
        f["updated_at"] = now_iso()
    fup_update(fn)


def settled(reg):
    return not any(c["status"] in ACTIVE for c in reg["children"])


@contextlib.contextmanager
def integ_lock():
    with wf_build.file_lock(os.path.join(wf_build.ROOT, "integration"), stale=7200, timeout=3600):
        yield


def norm(p):
    p = str(p).replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def path_match(path, pat):
    path, pat = norm(path), norm(pat)
    return path == pat or path.startswith(pat + "/") or fnmatch.fnmatchcase(path, pat)


def overlap(a, b):
    a, b = norm(a), norm(b)
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def risk_num(r):
    try:
        return int(str(r).strip().upper().lstrip("R"))
    except ValueError:
        return 9


def child_id(followup_ids):
    return "c" + hashlib.sha256(",".join(sorted(followup_ids)).encode()).hexdigest()[:6]


# ---------- propose ----------

def cmd_propose(out_file=None):
    top = toplevel() if wf_build else os.getcwd()
    block = read_block(top)
    reason = disabled_reason(block)
    cap = get_cap()
    if reason:
        res = {"disabled": True, "reason": reason, "cap": cap, "batch": []}
    else:
        checks = block_checks(block)
        items = [q for q in read_json(wf_build.FUP, {"items": []}).get("items", []) if q.get("status") == "ejected"]
        parent = list(range(len(items)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(items)):
            for j in range(i):
                if any(overlap(a, b) for a in items[i].get("owned_paths", []) for b in items[j].get("owned_paths", [])):
                    parent[find(i)] = find(j)
        groups = {}
        for i, q in enumerate(items):
            groups.setdefault(find(i), []).append(q)
        batch = []
        for g in groups.values():
            ids = sorted(q["id"] for q in g)
            batch.append({"id": child_id(ids), "followup_ids": ids,
                          "owned_paths": sorted({norm(p) for q in g for p in q.get("owned_paths", [])}),
                          "forbidden_paths": sorted({p for q in g for p in q.get("forbidden_paths", [])}),
                          "risk": max((q.get("risk", "R1") for q in g), key=risk_num), "checks": checks})
        batch.sort(key=lambda b: b["followup_ids"][0])
        res = {"disabled": False, "reason": "", "cap": cap, "batch": batch}
        if out_file:
            wf_build.atomic_write_json(out_file, {"batch": batch})
    return res


# ---------- start ----------

def spawn_supervisor(top):
    log = open(os.path.join(wf_build.ROOT, "supervisor.log"), "ab")
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        return subprocess.Popen([sys.executable, os.path.abspath(__file__), "run"], cwd=top, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=log, close_fds=True, **kw)
    finally:
        log.close()


def claim_pid(pid):
    def fn(reg):
        if not wf_build.pid_alive(reg.get("supervisor_pid")):
            reg["supervisor_pid"] = pid
    upd(fn)


def cmd_start(batch_file):
    top = toplevel()
    reason = disabled_reason(read_block(top))
    if reason:
        raise Err("disabled: " + reason)
    block = read_block(top)
    try:
        with open(batch_file, encoding="utf-8") as f:
            batch = json.load(f)["batch"]
    except Exception as ex:
        raise Err("cannot read batch file: %s" % ex)
    fups = {q["id"]: q for q in read_json(wf_build.FUP, {"items": []}).get("items", [])}
    seen, children = set(), []
    if not isinstance(batch, list) or not batch:
        raise Err("batch is empty")
    for b in batch:
        ids = b.get("followup_ids")
        if not isinstance(ids, list) or not ids or b.get("id") != child_id(ids):
            raise Err("unknown batch id: %s" % b.get("id"))
        for i in ids:
            if i not in fups:
                raise Err("unknown follow-up: %s" % i)
            if fups[i].get("status") != "ejected":
                raise Err("follow-up %s is not ejected" % i)
            if i in seen:
                raise Err("follow-up %s is in two children" % i)
            seen.add(i)
        packets = [fups[i] for i in ids]
        risk = max([str(b.get("risk", "R1"))] + [str(q.get("risk", "R1")) for q in packets], key=risk_num)
        cid, sd = b["id"], os.path.join(wf_build.ROOT, "children", b["id"])
        children.append({"id": cid, "followup_ids": list(ids), "owned_paths": [norm(p) for p in b.get("owned_paths", [])],
                         "forbidden_paths": sorted(set(b.get("forbidden_paths", [])) | {p for q in packets for p in q.get("forbidden_paths", [])}),
                         "risk": risk, "branch": "wf-build/child-" + cid, "worktree": os.path.join(wf_build.ROOT, "wt", cid),
                         "state_dir": sd, "pid": 0, "base_sha": "", "status": "queued", "reason": "", "exit_code": None,
                         "files": [], "result_path": os.path.join(sd, "result.json"), "log_path": os.path.join(sd, "log.txt"),
                         "merge_sha": None, "eval_sha": None})
        if not children[-1]["owned_paths"]:
            raise Err("child %s has no owned paths" % cid)
    if git(["status", "--porcelain", "--untracked-files=no"], top).out:
        raise Err("parent tree has tracked changes")
    old = read_reg()
    if old and not settled(old):
        raise Err("a child run is still active")
    sym = git(["symbolic-ref", "--short", "HEAD"], top, check=False)
    if sym.rc:
        raise Err("parent is on a detached HEAD")
    base = git(["rev-parse", "HEAD"], top).out
    for c in children:
        if git(["rev-parse", "--verify", "--quiet", "refs/heads/" + c["branch"]], top, check=False).rc == 0:
            raise Err("branch %s already exists; delete it or choose other follow-ups" % c["branch"])
        if os.path.exists(c["worktree"]):
            raise Err("worktree path exists: " + c["worktree"])
        c["base_sha"] = base
    iw = os.path.join(wf_build.ROOT, "wt", "integration")
    if os.path.exists(iw):
        git(["worktree", "remove", iw], top)
    run_id = uuid.uuid4().hex[:8]
    ib = "wf-build/integration-" + run_id
    os.makedirs(os.path.dirname(iw), exist_ok=True)
    git(["worktree", "add", "-b", ib, iw, base], top)
    new = {"run_id": run_id, "parent_branch": sym.out, "base_sha": base, "integration_branch": ib, "integration_worktree": iw,
           "supervisor_pid": 0, "checks": block_checks(block), "protected_paths": list(block.get("protected_paths") or []),
           "cap": get_cap(), "children": children, "integration_broken": None}

    def write_reg(reg):
        if reg.get("run_id"):
            if not settled(reg):
                raise Err("a child run is still active")
            ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            wf_build.atomic_write_json(os.path.join(wf_build.ROOT, "children.%s.json" % ts), dict(reg))
        for c in children:  # files left by an earlier run of the same child id must not be adopted (see adopt)
            for stale in ("pid.json", "result.json"):
                if os.path.isfile(os.path.join(c["state_dir"], stale)):
                    os.remove(os.path.join(c["state_dir"], stale))
        reg.clear()
        reg.update(new)
    upd(write_reg)

    def mark(f):
        for c in children:
            for it in f["items"]:
                if it["id"] in c["followup_ids"]:
                    it["status"], it["child_id"] = "offloaded", c["id"]
        f["updated_at"] = now_iso()
    fup_update(mark)
    proc = spawn_supervisor(top)
    claim_pid(proc.pid)
    return {"started": [c["id"] for c in children], "supervisor_pid": proc.pid}


# ---------- supervisor ----------

def build_argv(reg, c, packets):
    env_cmd = os.environ.get("WF_BUILD_CHILD_CMD")
    if env_cmd:
        argv = json.loads(env_cmd)
        if not isinstance(argv, list) or not argv:
            raise ValueError("WF_BUILD_CHILD_CMD must be a JSON array")
        return [str(a) for a in argv]
    claude = shutil.which("claude")
    if not claude:
        raise FileNotFoundError("claude not found")
    prompt = ("/wf-build Offloaded follow-ups %s\n\nPackets (JSON):\n%s\n\nChild rules: work and commit only on the current branch; "
              "stay inside the owned paths %s; run single commands (no ';', '&&' or pipes, compound commands are denied); "
              "never merge, push or offload; finish with: python3 ~/.claude/skills/wf-build/scripts/wf_build.py child-result "
              "--status green|red --summary \"<one line>\"") % (",".join(c["followup_ids"]), json.dumps(packets), json.dumps(c["owned_paths"]))
    tools = ["Bash(git add:*)", "Bash(git commit:*)", "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)",
             "Bash(python3 ~/.claude/skills/wf-build/scripts/wf_build.py:*)"] + ["Bash(%s:*)" % k for k in reg["checks"]]
    return [claude, "-p", prompt, "--agent", "wf-build-orchestrator", "--permission-mode", "acceptEdits", "--allowedTools"] + tools + \
           ["--no-session-persistence", "--output-format", "json"]


def prepare_worktree(top, c):
    """Create the child's branch and worktree at base_sha. Idempotent for a launch that died before its pid was
    recorded: an existing branch still at base_sha is reused (re-adding the worktree if it is gone). A branch that
    already has commits is never relaunched over."""
    r = git(["rev-parse", "--verify", "--quiet", "refs/heads/" + c["branch"]], top, check=False)
    if r.rc:
        git(["worktree", "add", "-b", c["branch"], c["worktree"], c["base_sha"]], top)
        return
    if r.out != c["base_sha"]:
        raise Err("branch %s already has commits from an earlier launch; inspect it before retrying" % c["branch"])
    if os.path.isdir(c["worktree"]):
        head = git(["rev-parse", "HEAD"], c["worktree"], check=False)
        if head.rc or head.out != c["base_sha"]:
            raise Err("worktree %s exists but is not at the child base" % c["worktree"])
        return
    git(["worktree", "prune"], top)
    git(["worktree", "add", c["worktree"], c["branch"]], top)


def child_env(c):
    env = {**os.environ, "WF_BUILD_STATE_DIR": c["state_dir"], "WF_BUILD_CHILD": "1", "WF_BUILD_CHILD_ID": c["id"]}
    env.pop("WF_BUILD_AUTO", None)  # children never run in auto mode; they keep their own restricted tool list
    return env


def launch(top, reg, c):
    packets_all = {q["id"]: q for q in read_json(wf_build.FUP, {"items": []}).get("items", [])}
    argv = build_argv(reg, c, [packets_all[i] for i in c["followup_ids"] if i in packets_all])
    prepare_worktree(top, c)
    os.makedirs(c["state_dir"], exist_ok=True)
    env = child_env(c)
    log = open(c["log_path"], "ab")
    try:
        kw = {"creationflags": 0x08000000} if os.name == "nt" else {"start_new_session": True}
        p = subprocess.Popen(argv, cwd=c["worktree"], env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kw)
    finally:
        log.close()
    wf_build.atomic_write_json(os.path.join(c["state_dir"], "pid.json"), {"pid": p.pid})
    return p


def adopt(c):
    """A queued child that an earlier supervisor launched but never recorded: return ("running", pid) if that
    process is alive, ("done", None) if it already wrote result.json, else None (launch normally)."""
    pid = read_json(os.path.join(c["state_dir"], "pid.json"), {}).get("pid")
    if wf_build.pid_alive(pid):
        return "running", pid
    if pid and os.path.isfile(c["result_path"]):
        return "done", None
    return None


def match_any(path, pats):
    return any(path_match(path, p) for p in pats)


def changed_files(base, sha, cwd):
    """Every path the child touched. --no-renames lists both sides of a rename, so moving a protected or unowned
    file into an owned path is still seen; -z keeps unusual names intact."""
    out = git(["diff", "--name-only", "--no-renames", "-z", "%s..%s" % (base, sha)], cwd).out
    return [norm(x) for x in out.split("\0") if x]


def mark_broken(reason):
    """Record (or with None, clear) that the integration worktree needs manual repair."""
    def fn(reg):
        reg["integration_broken"] = reason
    upd(fn)


def reset_integration(iw):
    """Undo an uncommitted merge and anything the checks changed. Only ever run in the supervisor-owned integration
    worktree, which holds no user work. True when the worktree is clean again."""
    git(["merge", "--abort"], iw, check=False)
    git(["restore", "--source=HEAD", "--staged", "--worktree", "--", "."], iw, check=False)
    git(["merge", "--abort"], iw, check=False)
    return not git(["status", "--porcelain", "--untracked-files=no"], iw).out and \
        git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], iw, check=False).rc != 0


def merge_into_integration(reg, c, sha):
    """Merge the evaluated sha without committing, run the checks on the result, then commit or abort. Nothing that
    failed is ever committed to the integration branch."""
    iw = reg["integration_worktree"]
    # A dirty worktree or a pending merge here is left over from a process that died mid-merge (we hold integ_lock,
    # so nobody else is using it). Reset it; only a reset that fails marks it broken, and a good one clears the flag.
    if reg.get("integration_broken") or git(["status", "--porcelain", "--untracked-files=no"], iw).out or (
            git(["rev-parse", "-q", "--verify", "MERGE_HEAD"], iw, check=False).rc == 0):
        if not reset_integration(iw):
            mark_broken("could not clean the integration worktree before merging " + c["id"])
            return False, "integration worktree needs manual repair", None
        mark_broken(None)
    # N4: a process that died after committing this merge but before recording it.
    if git(["rev-list", "--count", sha, "^HEAD"], iw).out == "0":
        return True, "", git(["rev-parse", "HEAD"], iw).out
    r = git(["merge", "--no-ff", "--no-commit", sha], iw, check=False)
    if r.rc:
        if not reset_integration(iw):
            mark_broken("could not undo the conflicted merge of " + c["id"])
        detail = (r.out or r.err).splitlines()[0][:200] if (r.out or r.err) else ""
        return False, ("merge conflict into integration: " + detail).rstrip(": "), None
    bad = run_checks(reg["checks"], iw)
    if not bad:
        dirty = git(["diff", "--name-only"], iw).out
        if dirty:
            bad = "checks modified tracked files: " + ", ".join(dirty.splitlines()[:5])
    if bad:
        if not reset_integration(iw):
            mark_broken("could not undo the failed merge of " + c["id"])
            bad += " (integration worktree left for manual repair)"
        return False, "after merge, " + bad, None
    cm = git(["commit", "-q", "-m", "Merge %s (%s) into integration" % (c["branch"], sha[:12])], iw, check=False)
    if cm.rc:
        if not reset_integration(iw):
            mark_broken("commit of the merge of %s failed" % c["id"])
        return False, "integration commit failed: " + (cm.err or cm.out)[:200], None
    return True, "", git(["rev-parse", "HEAD"], iw).out


def gate_reasons(reg, c, files):
    why = []
    if risk_num(c["risk"]) > 1:
        why.append("risk %s needs approval" % c["risk"])
    out = [f for f in files if not match_any(f, c["owned_paths"])]
    if out:
        why.append("files outside owned paths: " + ", ".join(out[:5]))
    prot = [f for f in files if match_any(f, list(PROTECTED_FLOOR) + list(reg.get("protected_paths", [])))
            or match_any(f, c["forbidden_paths"])]
    if prot:
        why.append("protected or forbidden paths: " + ", ".join(prot[:5]))
    return why


def evaluate(reg, c):
    """C8 validation. Returns (status, reason, files, sha). The diff is classified before any check runs, so code
    from a child that needs approval is never executed before a human has approved it."""
    wt, base = c["worktree"], c["base_sha"]
    res = read_json(c["result_path"], None)
    if not isinstance(res, dict) or res.get("status") != "green":
        return "needs_user", "child did not report green: %s" % (res.get("summary", "no result.json") if isinstance(res, dict) else "no result.json"), [], None
    if not os.path.isdir(wt):
        return "needs_user", "child worktree is missing", [], None
    if git(["status", "--porcelain"], wt).out:
        return "needs_user", "child worktree is not clean", [], None
    sha = git(["rev-parse", c["branch"]], wt).out
    if int(git(["rev-list", "--count", "%s..%s" % (base, sha)], wt).out or 0) <= 0:
        return "needs_user", "child made no commits", [], sha
    files = changed_files(base, sha, wt)
    why = gate_reasons(reg, c, files)
    if why:
        return "needs_approval", "; ".join(why), files, sha
    bad = run_checks(reg["checks"], wt)
    if bad:
        return "needs_user", "in child worktree, " + bad, files, sha
    return "auto", "", files, sha


def integrate(reg, c):
    with integ_lock():
        reg = read_reg()
        status, reason, files, sha = evaluate(reg, c)
        merge_sha = None
        if status == "auto":
            ok, reason, merge_sha = merge_into_integration(reg, c, sha)
            status = "integrated" if ok else "needs_user"
    set_child(c["id"], status=status, reason=reason, files=files, merge_sha=merge_sha, eval_sha=sha)
    if status == "needs_user":
        block_followups(c, reason)


def supervisor_loop(top):
    procs = {}
    while True:
        try:
            if supervisor_tick(top, procs):
                return
        except (SystemExit, Err):  # a lock timeout or a momentarily unreadable state file: try again next loop
            time.sleep(1)


def supervisor_tick(top, procs):
    """One supervisor iteration. True when the loop should end."""
    reg = read_reg()
    if not reg:
        return True
    for c in reg["children"]:
        if c["status"] != "running":
            continue
        p = procs.get(c["id"])
        if p is not None:
            rc = p.poll()
            if rc is None:
                continue
        elif wf_build.pid_alive(c.get("pid")):
            continue
        else:
            rc = None
        procs.pop(c["id"], None)
        if os.path.isfile(c["result_path"]):
            set_child(c["id"], status="done", exit_code=rc)
        else:
            reason = "child exited without result.json (exit code %s)" % rc
            set_child(c["id"], status="failed", exit_code=rc, reason=reason)
            block_followups(c, reason)
    reg = read_reg()
    running = sum(1 for c in reg["children"] if c["status"] == "running")
    for c in reg["children"]:
        if c["status"] != "queued" or running >= reg["cap"]:
            continue
        found = adopt(c)
        if found:
            set_child(c["id"], status=found[0], pid=found[1] or c.get("pid") or 0)
            running += found[0] == "running"
            continue
        try:
            p = launch(top, reg, c)
        except Exception as ex:
            reason = "launch failed: %s" % ex
            set_child(c["id"], status="failed", reason=reason)
            block_followups(c, reason)
            continue
        procs[c["id"]] = p
        set_child(c["id"], status="running", pid=p.pid)
        running += 1
    reg = read_reg()
    nxt = next((c for c in reg["children"] if c["status"] == "done"), None)
    if nxt:
        try:
            integrate(reg, nxt)
        except Exception as ex:
            reason = "integration error: %s" % ex
            set_child(nxt["id"], status="needs_user", reason=reason)
            block_followups(nxt, reason)
        return False
    reg = read_reg()
    if settled(reg):
        def clear(r):
            if settled(r) and r.get("supervisor_pid") in (os.getpid(), 0):
                r["supervisor_pid"] = 0
                return True
            return False
        if upd(clear):
            return True
    time.sleep(0.5)
    return False


def cmd_run():
    top = toplevel()
    me, parent = os.getpid(), os.getppid()

    def claim(reg):
        sp = reg.get("supervisor_pid")
        if sp and sp not in (me, parent) and wf_build.pid_alive(sp):
            return False
        reg["supervisor_pid"] = me
        return True
    if not read_reg() or not upd(claim):
        return {"ok": True, "ran": False}
    supervisor_loop(top)
    return {"ok": True, "ran": True}


# ---------- status / wait ----------

def restart_supervisor(top):
    def fn(reg):
        if wf_build.pid_alive(reg.get("supervisor_pid")):
            return False
        reg["supervisor_pid"] = spawn_supervisor(top).pid
        return True
    return upd(fn)


def cmd_status():
    reg = read_reg()
    if not reg:
        return {"supervisor": "none", "restarted": False, "settled": True, "children": []}
    work = not settled(reg)
    sp = reg.get("supervisor_pid")
    sup = "alive" if wf_build.pid_alive(sp) else ("dead" if (sp or work) else "none")
    restarted = False
    if work and sup != "alive":
        restarted = restart_supervisor(toplevel())
    reg = read_reg() or reg
    return {"supervisor": sup, "restarted": restarted, "settled": settled(reg),
            "children": [{"id": c["id"], "status": c["status"], "reason": c.get("reason", "")} for c in reg["children"]]}


def cmd_wait(timeout):
    end = time.time() + max(0.0, min(float(timeout), 540.0))
    while True:
        s = cmd_status()
        if s["settled"] or time.time() >= end:
            return s
        time.sleep(0.5)


# ---------- apply / abort ----------

def cleanup_child(top, c):
    if os.path.isdir(c["worktree"]):
        git(["worktree", "remove", c["worktree"]], top, check=False)
    git(["branch", "-d", c["branch"]], top, check=False)


FUP_LISTS = ("owned_paths", "forbidden_paths", "acceptance", "verify")


def valid_followup(q):
    if not isinstance(q, dict) or not all(isinstance(q.get(k), str) for k in ("id", "objective", "worker_class")):
        return False
    if not all(isinstance(q.get(k), list) for k in FUP_LISTS) or not q["owned_paths"] or not q["verify"]:
        return False
    return q.get("risk") in ("R0", "R1")


def valid_followups(res, cap=20):
    """(valid packets, number skipped) from a child result.json. Never raises."""
    raw = res.get("new_followups") if isinstance(res, dict) else None
    if not raw:
        return [], 0
    if not isinstance(raw, list):
        return [], 1
    good = [q for q in raw if valid_followup(q)][:cap]
    return good, len(raw) - len(good)


def cmd_apply(only_child):
    top = toplevel()
    reg = read_reg()
    if not reg:
        raise Err("no child run")
    cur = git(["symbolic-ref", "--short", "HEAD"], top, check=False)
    if cur.rc or cur.out != reg["parent_branch"]:
        raise Err("parent must be on branch %s" % reg["parent_branch"])
    if git(["status", "--porcelain", "--untracked-files=no"], top).out:
        raise Err("parent tree has tracked changes")
    with integ_lock():
        reg = read_reg()
        if only_child:
            c = child_of(reg, only_child)
            if not c:
                raise Err("unknown child " + only_child)
            if c["status"] != "needs_approval":
                raise Err("child %s is %s, not needs_approval" % (only_child, c["status"]))
            if not c.get("eval_sha") or git(["rev-parse", c["branch"]], top).out != c["eval_sha"]:
                raise Err("branch %s moved since it was evaluated; it is not what was shown for approval" % c["branch"])
            ok, reason, sha = merge_into_integration(reg, c, c["eval_sha"])
            if not ok and reason == "integration worktree needs manual repair":
                raise Err("integration worktree needs manual repair; child %s is still needs_approval" % only_child)
            if not ok:
                set_child(c["id"], status="needs_user", reason=reason)
                block_followups(c, reason)
                raise Err("child %s failed integration: %s" % (only_child, reason))
            set_child(c["id"], status="integrated", reason="", merge_sha=sha)
            reg = read_reg()
        integrated = [c for c in reg["children"] if c["status"] == "integrated"]
        if not integrated:
            return {"applied": [], "merge_sha": None}
        r = git(["merge", "--no-ff", "--no-edit", reg["integration_branch"]], top, check=False)
        if r.rc:
            git(["merge", "--abort"], top, check=False)
            raise Err("merge into parent conflicted and was aborted: " + (r.err or r.out)[:200])
        msha = git(["rev-parse", "HEAD"], top).out
        ids = [c["id"] for c in integrated]
        results, skipped = {}, {}
        for c in integrated:
            try:
                res = read_json(c["result_path"], {})
            except Err:
                res = {}
            results[c["id"]], bad = valid_followups(res)
            if bad:
                skipped[c["id"]] = bad

        def fup(f):
            have = {q["id"] for q in f["items"]}
            for c in integrated:
                for it in f["items"]:
                    if it["id"] in c["followup_ids"]:
                        it["status"], it["evidence"] = "pass", "child %s applied %s" % (c["id"], msha)
                for q in results[c["id"]]:
                    nid = "%s/%s" % (c["id"], q["id"])
                    if nid not in have:
                        f["items"].append({**q, "id": nid, "status": "pending", "origin": "child " + c["id"]})
                        have.add(nid)
            f["updated_at"] = now_iso()

        fup_update(fup)

        def mark(rg):
            for c in rg["children"]:
                if c["id"] in ids:
                    c["status"] = "applied"
        upd(mark)
    for c in integrated:
        cleanup_child(top, c)
    out = {"applied": ids, "merge_sha": msha}
    if skipped:
        out["skipped_followups"] = skipped
    return out


def kill_pid(pid):
    if pid == os.getpid() or not wf_build.pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
    else:
        import signal
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass


def cmd_abort():
    top = toplevel()
    reg = read_reg()
    if not reg:
        raise Err("no child run")
    pids = [reg.get("supervisor_pid")] + [c.get("pid") for c in reg["children"] if c["status"] == "running"]
    for p in pids:
        kill_pid(p)
    end = time.time() + 10
    while time.time() < end and any(wf_build.pid_alive(p) for p in pids):
        time.sleep(0.2)
    kept = []
    paths = [c["worktree"] for c in reg["children"]] + [reg["integration_worktree"]]
    for p in paths:
        if not os.path.isdir(p):
            continue
        for attempt in range(4):
            if git(["worktree", "remove", p], top, check=False).rc == 0:
                break
            time.sleep(0.5)
        if os.path.isdir(p):
            kept.append(p)
    git(["worktree", "prune"], top, check=False)
    ids = [c["id"] for c in reg["children"] if c["status"] != "applied"]
    fids = {i for c in reg["children"] if c["status"] != "applied" for i in c["followup_ids"]}

    def back(f):
        for it in f["items"]:
            if it["id"] in fids and it.get("status") == "offloaded":
                it["status"] = "ejected"
                it.pop("child_id", None)
        f["updated_at"] = now_iso()
    fup_update(back)
    with wf_build.file_lock(wf_build.CHILDREN):
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        os.replace(wf_build.CHILDREN, os.path.join(wf_build.ROOT, "children.%s.json" % ts))
    return {"aborted": ids, "kept_worktrees": kept}


# ---------- CLI ----------

def emit(obj, code=0):
    sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return code


def main(argv=None):
    try:
        if wf_build is None:
            raise Err(IMPORT_ERROR)
        p = argparse.ArgumentParser(prog="wf_parallel.py", allow_abbrev=False)
        s = p.add_subparsers(dest="cmd", required=True)
        a = s.add_parser("propose", allow_abbrev=False)
        a.add_argument("--out")
        a = s.add_parser("start", allow_abbrev=False)
        a.add_argument("--batch", required=True)
        s.add_parser("run")
        s.add_parser("status")
        a = s.add_parser("wait", allow_abbrev=False)
        a.add_argument("--timeout", type=float, default=540)
        s.add_parser("apply", allow_abbrev=False)
        a = s.add_parser("approve", allow_abbrev=False)
        a.add_argument("child")
        s.add_parser("abort", allow_abbrev=False)
        z = p.parse_args(argv)
        if z.cmd == "propose":
            return emit(cmd_propose(z.out))
        if z.cmd == "start":
            return emit(cmd_start(z.batch))
        if z.cmd == "run":
            return emit(cmd_run())
        if z.cmd == "status":
            return emit(cmd_status())
        if z.cmd == "wait":
            return emit(cmd_wait(z.timeout))
        if z.cmd == "apply":
            return emit(cmd_apply(None))
        if z.cmd == "approve":
            return emit(cmd_apply(z.child))
        return emit(cmd_abort())
    except SystemExit as e:
        return emit({"error": e.code if isinstance(e.code, str) else "exited with code %s" % e.code}, 1)
    except Exception as ex:
        return emit({"error": str(ex) or type(ex).__name__}, 1)


if __name__ == "__main__":
    sys.exit(main())
