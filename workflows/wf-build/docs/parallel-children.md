# Parallel child runs: contracts

Frozen contracts for offloading ejected follow-ups to child wf-build orchestrators. The scripts
(`wf_build.py`, `wf_parallel.py`), `SKILL.md` and the tests implement exactly this. Change this file first,
then the code.

Scope: only follow-ups of the current feature that the fast lane has **ejected** to the full workflow. The R0/R1
fast-lane drain is unchanged. Children never start their own children (depth 1). Nothing pushes or touches a
remote. Off by default (`parallelism.children: 0`).

## C3 Environment

| Variable | Meaning |
| --- | --- |
| `WF_BUILD_STATE_DIR` | If set and non-empty, it is the state root (`ROOT`) used verbatim (after `~` expansion and `abspath`), instead of `~/.claude/wf-build/state/<repo>-<hash>/`. Inherited by every subprocess a child starts, so builders inside a child also see the child's state. |
| `WF_BUILD_CHILD=1` | Marks a child session. `wf_build.py` exits with code 2 and a message on stderr, for every command, if `WF_BUILD_STATE_DIR` is unset or empty. `wf_parallel.py propose` reports `disabled` with reason `child session`, and `start` refuses. |
| `WF_BUILD_CHILD_ID` | The child id, set by the supervisor for each child. |
| `WF_BUILD_CHILD_CMD` | Tests only. A JSON array of argv that replaces the C7 launch command. It runs with the same cwd and env as a real child. |
| `WF_BUILD_CONFIG` | Path to `routing.json` (set by `settings.fragment.json`). Defaults to `~/.claude/wf-build/routing.json`. |

## C4 `routing.json` `parallelism.children`

An integer, shipped as `0`, recommended `2`. `0`, a missing key or an invalid value disables offload. Otherwise it
is the cap on concurrently running children. The builder and mechanical caps still apply inside each child run.

## C5 Locked state (`wf_build.py`)

`wf_build.py` exposes these helpers for import by `wf_parallel.py`:

- `pid_alive(pid) -> bool`. POSIX: `os.kill(pid, 0)`, where `PermissionError` means alive. Windows: `ctypes`
  `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` plus `GetExitCodeProcess == STILL_ACTIVE (259)`. Never
  `os.kill` on Windows, because it terminates the process. `pid <= 0` or `None` means not alive.
- `file_lock(path, stale=None, timeout=60)`, a context manager: an exclusive kernel advisory lock on `<path>.lock`
  (`msvcrt.locking` on Windows, `fcntl.flock` elsewhere). The lock file is never deleted. The OS drops the lock when
  the holder exits, so a crash never leaves a stale lock and a live holder is never robbed. It polls every 20 ms and
  raises `SystemExit` with a message after `timeout` seconds. `stale` is accepted for compatibility and ignored.
  (Revision: the first design, an `O_EXCL` lock file broken by PID or age via rename, lost writes under load, because
  a waiter could rename away a new holder's lock after the old holder exited. No rename-based break can be made
  atomic, so it was replaced.)
- `atomic_write_json(path, data)`. Writes `<path>.<uuid4>.tmp` in the same folder, then `os.replace`. On Windows
  it retries `os.replace` up to 20 times, 50 ms apart, on `PermissionError`.
- `locked_update(path, fn, default)`. Under `file_lock(path)`: read the JSON (or `copy.deepcopy(default)` if
  missing), call `fn(data)`, which mutates in place and may return a value, then `atomic_write_json`. Returns
  `fn`'s return value.
- `prune_fup(x)` keeps every item whose status is in `OPEN_FUP = ("pending", "blocked", "ejected", "offloaded")`,
  plus the most recent 20 other items.
- `ROOT`, `CUR`, `FUP` and `CHILDREN = os.path.join(ROOT, "children.json")` as module globals, computed at
  import from `WF_BUILD_STATE_DIR` or the git common dir. Importing has no side effects besides that computation
  and the C3 child guard.

`main()` holds `file_lock(CUR)` from load to save for every task command (`init`, `add-task`, `result`, `ready`,
`status`, `approve`), and `file_lock(FUP)` from load to save for every `followup-*` command. Only one of the two is
held at a time. The CLI and output of existing commands are unchanged, except:

- `followup-result --status` also accepts `offloaded`.
- New: `child-result --status green|red --summary <text>`. Only valid when `WF_BUILD_CHILD=1` (otherwise exit 2).
  It writes C6 `<ROOT>/result.json` with `atomic_write_json`, using `head_sha = git rev-parse HEAD` in the cwd
  and `new_followups` = the child's own `followups.json` items with status `pending`, as full packets.

## C6 Child result file

`<child state dir>/result.json`: `{"status": "green"|"red", "head_sha": str|null, "summary": str,
"new_followups": [packet, ...]}`. Only `child-result` writes it.

## C2 Children registry

`<parent ROOT>/children.json`, written only through `locked_update(CHILDREN, ...)`:

```json
{"run_id": "", "parent_branch": "", "base_sha": "", "integration_branch": "wf-build/integration-<run_id>",
 "integration_worktree": "<ROOT>/wt/integration", "supervisor_pid": 0, "checks": ["..."],
 "protected_paths": ["..."], "cap": 2,
 "children": [{"id": "c<6 hex>", "followup_ids": [], "owned_paths": [], "forbidden_paths": [], "risk": "R1",
   "branch": "wf-build/child-<id>", "worktree": "<ROOT>/wt/<id>", "state_dir": "<ROOT>/children/<id>",
   "pid": 0, "base_sha": "", "status": "queued", "reason": "", "exit_code": null, "files": [],
   "result_path": "<state_dir>/result.json", "log_path": "<state_dir>/log.txt", "merge_sha": null,
   "eval_sha": null}],
 "integration_broken": null}
```

Child status values and transitions:

`queued -> running -> done -> (integrated | needs_approval | needs_user)`, `queued|running -> failed` (launch
error, or the process died without a result), `needs_approval -> integrated` (after `approve`, which also
re-runs checks), `integrated -> applied`. Terminal for the supervisor: `integrated`, `needs_approval`, `needs_user`,
`failed`, `applied`. `settled` means no child is `queued`, `running` or `done`.

## C7 Child launch

The supervisor runs each child with cwd set to its worktree, env set to the parent env plus
`WF_BUILD_STATE_DIR=<state_dir>`, `WF_BUILD_CHILD=1` and `WF_BUILD_CHILD_ID=<id>`, and stdout and stderr sent to
`log_path`. Unless `WF_BUILD_CHILD_CMD` is set, argv is:

```
<shutil.which("claude")> -p <prompt> --agent wf-build-orchestrator --permission-mode acceptEdits
  --allowedTools "Bash(git add:*)" "Bash(git commit:*)" "Bash(git status:*)" "Bash(git diff:*)"
  "Bash(git log:*)" "Bash(python3 ~/.claude/skills/wf-build/scripts/wf_build.py:*)" "Bash(<check>:*)"...
  --no-session-persistence --output-format json
```

There is one `Bash(<check>:*)` rule per batch check command. Never `--dangerously-skip-permissions` or
`bypassPermissions`. The prompt starts with `/wf-build Offloaded follow-ups <id>`, includes the packets as JSON,
and states the child rules: work and commit only on the current branch, stay inside the owned paths, run single
commands (no `;`, `&&` or pipes, because compound commands are denied), never merge, push or offload, and finish
with `python3 ~/.claude/skills/wf-build/scripts/wf_build.py child-result --status green|red --summary "<one line>"`.

Spike (Windows, Claude Code 2.1.332): with these flags a headless child edited a file, ran the check and committed.
Exact-match rules such as `Bash(python3 check.py)` are denied when the child adds arguments, so rules use the
`:*` prefix form. A denied command makes the child continue without it rather than hang.

## C1 `wf_parallel.py` CLI

Every subcommand prints exactly one compact JSON object (`json.dumps(obj, separators=(",", ":"))`) on stdout. It
exits 0 on success and 1 on error, and an error prints `{"error": "<message>"}`. Run it from the parent repo.

- `propose [--out FILE]` -> `{"disabled": bool, "reason": str, "cap": int, "batch": [{"id", "followup_ids",
  "owned_paths", "forbidden_paths", "risk", "checks"}]}`. Disabled (with an empty batch) when the cap is 0
  (`children=0`), in a child (`child session`), or when the CLAUDE.md `wf_build` block has no `affected` or `unit`
  command (`no checks in CLAUDE.md wf_build block`). Otherwise it takes the parent follow-ups with status
  `ejected`, and groups items whose owned paths overlap (equal, or one is a folder prefix of the other) into one
  child with union-find. `id = "c" + sha256(",".join(sorted followup_ids))[:6]`, `risk` is the highest item risk,
  and `checks` is the `affected` then `unit` commands from the CLAUDE.md `wf_build` block, de-duplicated, without
  `n/a`. `--out` also writes `{"batch": [...]}` to FILE.
- `start --batch FILE` -> `{"started": [ids], "supervisor_pid": int}`. Refuses when disabled, when the parent
  tree has tracked changes (`git status --porcelain --untracked-files=no`), when a registry child is still
  queued, running or done, or when a batch id or follow-up is unknown or not `ejected`. It records `base_sha`
  (parent `HEAD`), `parent_branch`, `checks`, `protected_paths` (from CLAUDE.md) and the cap, then creates the
  integration branch and its worktree at `base_sha`, marks each follow-up `offloaded` with `child_id`, writes the
  registry with every child `queued`, and spawns the detached supervisor (`run`). On Windows it uses
  `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`, on POSIX `start_new_session=True`.
- `run`, the internal supervisor. It exits at once if another live supervisor is recorded, and otherwise records
  its own pid. Each loop (0.5 s) it: marks exited children `done`, or `failed` on a launch error, using the
  `Popen` handle or `pid_alive` after a restart; starts queued children up to the cap, creating the branch and
  worktree at `base_sha` just before launch; and integrates at most one `done` child (serially). It exits when
  settled and clears `supervisor_pid`. Restart safety: right after launching, it writes `<state_dir>/pid.json`. A
  queued child whose `pid.json` pid is alive is adopted as `running`, and one whose pid is dead but which wrote
  `result.json` is adopted as `done`. An existing child branch still at `base_sha` is reused (re-adding a missing
  worktree), and a branch with commits is never relaunched over (the child fails). `start` deletes stale
  `pid.json` and `result.json` of its children when it writes the new registry.
- `status` -> `{"supervisor": "alive"|"dead"|"none", "restarted": bool, "settled": bool, "children": [{"id",
  "status", "reason"}]}`. Restarts a dead supervisor if work remains.
- `wait --timeout S` waits until settled or `min(S, 540)` seconds, then prints the `status` object. Settling is
  not an error.
- `apply` and `approve ID` require the parent's current branch to be `parent_branch` and the tracked tree to be
  clean. With `approve ID`, that child must be `needs_approval`: it is merged into the integration worktree and
  re-checked exactly like an auto child (and on failure becomes `needs_user`). Then it merges the integration
  branch into the parent (`git merge --no-ff --no-edit`). On conflict it runs `git merge --abort` and errors. On
  success every `integrated` child becomes `applied`, its follow-ups get status `pass` with evidence `child <id>
  applied <merge_sha>`, its `new_followups` are copied into the parent `followups.json` as `pending` with id
  `<child id>/<id>` and `origin: "child <id>"` (skipping ids that already exist), and its worktree is removed and
  its branch deleted (`git branch -d`). Returns `{"applied": [ids], "merge_sha": str|null}`.
- `abort` terminates live child and supervisor pids, removes clean worktrees (`git worktree remove`, without
  force, keeping and reporting dirty ones), runs `git worktree prune`, keeps every branch, sets `offloaded`
  follow-ups back to `ejected`, and archives the registry to `children.<UTC timestamp>.json`. Returns
  `{"aborted": [ids], "kept_worktrees": [paths]}`.

## C8 Integration gate

When a child is `done`, the supervisor validates it, and any failure makes it `needs_user` with a reason:

1. `result.json` exists and `status == "green"`.
2. The child worktree is clean (`git status --porcelain` is empty).
3. The branch has commits ahead of `base_sha`. The branch head is pinned as `eval_sha`, and everything after this
   uses that sha, not the branch name.

**Classify before running anything.** It runs `files = git diff --name-only --no-renames -z base_sha..eval_sha`.
With `--no-renames`, both sides of a rename are listed, so moving a protected or unowned file into an owned path is
still caught. A child is **auto-applicable** only if:

- its risk is `R0` or `R1`,
- every file matches one of its owned paths (equal, under a folder prefix, or `fnmatch`), and
- no file matches a protected path, a packet forbidden path, or the built-in floor (`CLAUDE.md`, `.claude/**`,
  `.github/**`).

Matching uses `fnmatch`, where `*` may cross `/`, so it over-approximates and fails safe. Any other child is
`needs_approval`: its checks are **not** run and it is **not** merged until `approve`. Code from a child that
needs approval therefore never runs before a human has approved it.

An auto child then has every check re-run in its worktree (`shell=True`, timeout 1800 s), and a failure makes it
`needs_user`. Next, the supervisor merges `eval_sha` into the integration worktree **without committing**
(`git merge --no-ff --no-commit`) and runs the checks on the result.

- If the checks pass and they left no tracked change (`git diff --name-only` is empty), it commits the merge, and
  the child becomes `integrated` with `merge_sha`.
- On a conflict, a failed check, or a check that changed tracked files, it undoes the merge, and the child becomes
  `needs_user`. Undoing is `git merge --abort`, then `git restore --source=HEAD --staged --worktree -- .` (only in
  the integration worktree, which never holds user work), then `--abort` again.
- Before every merge, a dirty worktree or a pending merge (left by a process that died mid-merge) is reset
  the same way, and a successful reset clears `integration_broken`. A merge of an sha that is already in the
  integration branch succeeds without a new commit, which covers a crash after the commit.
- If the worktree is still not clean after a reset, the registry records `integration_broken`. Every later merge then
  refuses with `needs_user` until someone repairs it by hand. `approve` refuses instead and leaves the child `needs_approval`.

Nothing that failed is ever committed to the integration branch. A `needs_user` or `failed` child marks its parent
follow-ups `blocked`, with the reason as evidence, and its branch and worktree are kept.

`approve <id>` refuses unless the branch is still at `eval_sha`, so what gets merged is what was shown for
approval. It then runs the same no-commit merge and checks.

**Approval is enforced, not just asked for.** `settings.fragment.json` puts these commands under `ask`, which
overrides the allow entry for the script, so they always raise a Claude Code permission prompt:

- `wf_parallel.py start:*`, which starts children
- `wf_parallel.py approve:*`, which merges work that needs approval. Approval is its own subcommand, and every
  parser sets `allow_abbrev=False`, so no spelling such as `apply --child=<id>` or an abbreviated option slips past
  the rule
- `wf_parallel.py abort:*`, which stops processes

Plain `apply` only merges children the gate already classified as auto.

The supervisor calls git only through one helper. It allows exactly these subcommands:

- `worktree add|remove|prune`
- `merge` (including `--abort` and `--no-commit`)
- `commit`
- `restore`
- `rev-parse`, `rev-list`, `status`, `diff`, `log`
- `branch` (create or `-d`)
- `symbolic-ref`

It refuses `--force`, `-f`, `-D`, `--hard`, `reset`, `push`, `pull`, `fetch`, `clean` and `checkout`. It runs outside
the policy hook, which is why the set is fixed and tested.
