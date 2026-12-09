# wf-build auto mode

`claude --workflow wf-build --auto` runs wf-build unattended, from task to open pull requests. To resume a stopped run,
include the flag again: `claude --workflow wf-build --auto --continue`.

## How it works

- The launcher replaces `--auto` with `--settings ~/.claude/wf-build/auto-settings.json`, adds one system-prompt line
  (`wf-build auto mode is ON`) that the skill looks for, and sets `WF_BUILD_AUTO=1`, which the hooks look for. It
  refuses your own `--settings`, `--append-system-prompt` or `--permission-mode` alongside.
- `auto-settings.json` registers `hooks/wf-build-auto.py` twice. Before every tool call it denies harmful actions. When
  Claude Code is about to prompt, it answers: allow, unless the guard denies it. If the hook fails, the call is denied.
- Your global settings are not changed. Global `deny` rules still apply.
- Parallel child runs never run in auto mode; they keep their restricted tool list.

## What is denied

| Area | Denied |
|---|---|
| Publishing | Any push except `git push [-u] <remote> <branch>` or `HEAD:<branch>` to a branch other than `main`, `master` or the remote's default; merging a pull request; `gh api` writes; releases; workflow runs |
| Losing work | Hard resets, forced clean, forced checkout, forced branch or worktree removal, discarding a whole folder, deleting reflogs or stashes |
| Deleting | Recursive deletes outside the project's worktrees and the temp folder, of a worktree itself or its git data, or of a target the guard cannot work out |
| Writing | File-tool writes, redirections and common file commands (`cp`, `mv`, `rm`, `touch`, `mkdir`, `tee`, `sed -i`, downloads, and PowerShell's equivalents) outside the worktrees, the temp folder and wf-build's state; Claude Code settings and hooks; git hooks; `WF_BUILD_AUTO` |
| Private files | Dotenv, key, credential and secret files, as in the normal deny list |
| Production | Running migrate, deploy or publish; terraform, kubectl, helm and cloud commands that are not read-only; ssh and scp; dropping databases |
| Machine | sudo and similar; piping text or downloads into a shell |
| Tools | Prompts for tools wf-build does not use (MCP, web, questions) are denied, not allowed |

A command the guard cannot parse, or cannot check within 20 seconds, is denied with advice to simplify it.

## Limits

The guard stops mistakes, not an adversary. It reads commands; it cannot see inside scripts, build tools, package
install hooks or inline program code, all of which run without a prompt. So:

- run it in a container or VM, without production credentials;
- turn on branch protection for your default branch;
- read the pull requests before merging.

The remote's default branch is read from `refs/remotes/<remote>/HEAD`, or asked of the remote when that is missing. If
the remote does not answer, the push is denied; `git remote set-head origin -a` records it.

## Low RAM

`wf_mem.py wait --step ID` waits for free memory and counts reruns. Tune it under `auto` in `routing.json`:
`min_free_mb` (2048), `wait_seconds` (90, the maximum), `max_waits` (5), `max_reruns` (3).

## Counts

Each run's denials (by kind) and memory reruns are counted in `auto-telemetry.json` in the project's wf-build state
folder, for the last 20 runs. Only counts are kept, never commands or paths. `wf_auto.py report` prints the current run's.

## Probe record

2026-12-08, Windows 11, Claude Code 2.1.340, in a throwaway repository with a local remote, headless (`claude -p`):

| Question | Result |
|---|---|
| Does a `PermissionRequest` hook answer a global `ask` rule for the orchestrator? | Yes |
| ...and for a worker it launched? | Yes |
| Is an unanswered request still refused? | Yes |
| Does `WF_BUILD_AUTO` reach hooks, in both? | Yes |
| Does `onFailure: block` deny when a hook crashes? | Yes (2.1.295 or later is needed) |
| Does the agent's `maxTurns` limit the main session? | No (6 turns ran with a limit of 2), so a long run is not cut short |

Not probed: an interactive terminal session, macOS and Linux.
