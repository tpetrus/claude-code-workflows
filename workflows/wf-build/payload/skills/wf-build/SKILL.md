---
name: wf-build
description: Execute a production software task through the full wf-build workflow: expensive orchestration, parallel bounded builders/mechanicals, deterministic verification, independent review, and risk-based approval. Start it with `claude --workflow wf-build`.
model: opus
effort: medium
---
# wf-build

## Entry gate
0. This skill runs only in a session started as the `wf-build-orchestrator` agent (`claude --workflow wf-build`, which runs `claude --agent wf-build-orchestrator`). If this session is not that agent, stop before doing anything else and tell the user to restart with `claude --workflow wf-build` and run `/wf-build <task>` there.
   Auto mode is on only when the system prompt contains the line `wf-build auto mode is ON`; then follow Auto mode below, which overrides every later instruction here to ask the user, wait for approval, or stop for either. If the arguments start with `--auto` without that line, stop and tell the user to restart with `claude --workflow wf-build --auto`. With that line, drop a leading `--auto`. Anywhere later in the arguments it is just part of the task.
1. Read `~/.claude/wf-build/routing.json`.
2. Read repo guidance and discover real verification commands.
3. If `$ARGUMENTS` starts with `--plan "<path>"`, follow Plan intake below; the rest of the arguments is the feature title. Run `python3 ~/.claude/skills/wf-build/scripts/wf_build.py init --title "<title>"` (without the `--plan` part).
4. Fail closed if applicable commands (install, format, lint, typecheck, unit, integration, build, security, affected-scope) are not explicitly documented in the repository's `CLAUDE.md`, README, contribution guide, package scripts or architecture docs: ask the user to add them. Never invent commands.

## Flow
INTAKE -> DISCOVER -> SPECIFY -> PLAN -> APPROVAL? -> EXECUTE_DAG -> INTEGRATE -> REVIEW -> REPAIR -> FINAL_GATE -> MERGE_DECISION.

## Plan intake (`--plan`)
Optional input from the wf-plan workflow: an exported `<slug>.plan.json` of settled requirements. Without `--plan`, nothing here applies.
1. Run `python3 ~/.claude/skills/wf-plan/scripts/wf_plan.py verify "<path>"`. If wf-plan is not installed, the command fails, or it does not print `VERIFIED`, stop and report; never edit the plan file.
2. Compare `handoff.wf_build.base_revision` with `git rev-parse HEAD`. If they differ, tell the user which files changed since planning and ask whether to proceed.
3. Adopt the plan's acceptance criteria and settled decisions as the spec; do not re-brainstorm them. If the plan conflicts with the repository, stop and ask.
4. Freeze every contract in `freeze_first` before dispatching any worker.
5. Refine `draft_dag` using `assets/task-template.json` (same keys). `owned_paths` are drafts: re-verify against the current tree. Fill `verify` from the repository command contract, never from the plan. The risk class from this workflow is authoritative and may only be raised.
6. Record each task with `wf_build.py add-task`, mapping `worker_class` to `role` and `objective` to `title`; carry the remaining fields as extras. `wf_build.py` itself is unchanged.

## Decomposition score
Delegate only when the task has a stable contract, disjoint write surface, sufficient context, a local verifier, and meaningful critical-path reduction. Keep ambiguous design, shared contracts, and integration with the orchestrator.

## Task packet
Every task must specify id, role, title, dependencies, base revision, inputs, owned paths, forbidden paths, acceptance criteria, verification command, expected output, retry budget, and escalation triggers. Record it with `wf_build.py add-task` before dispatch.

## Execution
Launch only ready tasks. Use at most 3 builders, 4 mechanicals, and 5 total subagents. Builders use worktree isolation. Mechanical tasks must be procedural. After each worker, run the designated verifier and record results. Do not trust self-reported success.

## Review
For R2+, auth, data, migration, payment, infrastructure, concurrency, or external-input changes, run the independent reviewer after integration. Block critical/high-confidence findings. Non-blocking medium/low findings are not fixed inline and not left as prose: while context is hot, record each as a complete follow-up packet with `wf_build.py followup-add` (see Follow-up fast lane).

## Follow-up fast lane
Nice-to-have cleanups and fixes must stay cheap without losing dependability. The expensive part of a follow-up is re-establishing context, so pay it once: capture a complete task packet (objective, worker_class, owned/forbidden paths, acceptance, verify, risk, origin) in the project's `followups.json` (under `~/.claude/wf-build/state/<project>-<hash>/`, or `WF_BUILD_STATE_DIR` when set) at the moment the finding surfaces. Later execution is a lookup, not a re-plan.

Qualification (fail closed): fast-lane items must be R0/R1 with a complete packet, a deterministic verifier that fully covers the change, and no shared contract, protected path, dependency, CI, auth, or schema surface. Anything else is ejected to the full workflow.

Execution: no orchestrator re-planning. Deterministic-first: if a formatter, lint --fix, codemod, or generator covers the item, the procedure is that command and the route is mechanical (Haiku low). Items needing local judgment go to a builder at Sonnet low. Group 3-5 items by ownership area into one worker session per batch; drain immediately after the main run while caches are warm. Run affected-scope verification per item and the full configured gates once per batch. Skip adversarial review only where deterministic gates fully cover the change; otherwise use a diff-only Sonnet-medium review.

Escalation and calibration: retry once at tier, then escalate one tier; after a second verification failure, eject to the full workflow (`wf_build.py followup-result --status ejected`). Record outcomes per item in telemetry; if more than 10% of the trailing 20 fast-lane items escalate, raise the default fast-lane route one tier. Routing details live in `routing.json` under `followup_fast_lane`.

Retention: state never grows unbounded. `wf_build.py` prunes resolved follow-ups to the most recent 20 (pending, blocked, ejected and offloaded items are always kept). Cap orchestration telemetry at the trailing 200 entries when writing it. State is scoped per project root and shared across that project's worktrees, except a child run, which has its own `WF_BUILD_STATE_DIR`. State writes are locked, so concurrent runs in one repo are safe.

## Parallel child runs
Ejected follow-ups of the current feature can run as child wf-build orchestrators with fresh context, instead of waiting for a fresh session. The contracts are in `~/.claude/wf-build/docs/parallel-children.md`; the script is `python3 ~/.claude/skills/wf-build/scripts/wf_parallel.py`, and every subcommand prints one compact JSON line.
1. When follow-ups have been ejected and you would otherwise leave them for a fresh session, run `wf_parallel.py propose --out <scratch>/batch.json`. If it reports `disabled` (`parallelism.children` is 0, which is the default, or this session is itself a child), behave exactly as before: tell the user which ejected follow-ups remain and stop. Never start children from a child.
2. Otherwise, make sure the parent's tracked tree is clean (`start` refuses otherwise; ask before committing on the user's behalf). Show one batch approval listing each proposed child (id, follow-ups, owned paths, risk) and the cap. Only on approval, run `wf_parallel.py start --batch <scratch>/batch.json`. `start`, `approve` and `abort` always raise a permission prompt as well (settings `ask` rules), so the user confirms each one in Claude Code itself.
3. A detached supervisor runs the children, at most `children` at once, each in its own worktree, branch and state dir, and merges each green, in-scope R0/R1 child serially into an integration branch, committing only after the checks pass on the merged result. A child that needs approval has none of its code run before approval. Follow progress with `wf_parallel.py wait --timeout 500` (or `status` between turns). Report one line per child, never the logs.
4. When settled: run `wf_parallel.py apply` with a clean tree. It applies every `integrated` child to the current branch, records their follow-ups as `pass`, copies their new follow-ups back as `<child id>/<id>`, and removes their worktrees. Then run the full configured gates once.
5. For each `needs_approval` child (R2+, protected path, forbidden path or a file outside its owned paths), show one approval prompt with `git diff --stat <base_sha>..<branch>` and the reason. Run `wf_parallel.py approve <id>` only on approval.
6. For each `needs_user` or `failed` child (red, no commits, unclean worktree, failed checks or conflict), its follow-ups are already `blocked` and its branch and worktree are kept. Ask the user one question: keep the branch for manual work, retry, or discard. Retry and discard need the kept branch and worktree gone first; the scripts never force-delete, so ask the user to remove them (`git worktree remove <path>`, then delete the branch). For a retry, then run `followup-result --status ejected` on its follow-ups and propose again. Run `wf_parallel.py abort` only after the others are applied.
Child sessions: follow the workflow normally, work and commit only on the current branch inside the owned paths, run single commands (compound commands are denied), and finish with `wf_build.py child-result --status green|red --summary "<one line>"`.

## Auto mode
The user is away. Never ask, never wait for approval, and end with open pull requests and a report. A guard hook denies harmful actions with a reason; nothing prompts. Details: `~/.claude/wf-build/docs/auto-mode.md`.

Decisions. Keep a log of every decision that would normally be asked: what, choice, reason. It goes in the final summary and in the body of the pull request it affects.

| Normally | In auto mode |
|---|---|
| Plan approval, changed base revision, plan conflicting with the repository, scope choice, R2+ work, child batch | Proceed on your recommendation and log it |
| A `needs_approval` child | Run the independent reviewer on its diff. Pass: `wf_parallel.py approve`. Otherwise leave it and report |
| A `needs_user` or `failed` child | Keep its branch and worktree, and report it |
| Work that needs production data or access (including running migrations, deploys or publishing) | Skip it and everything that depends on it; finish the rest; report. Writing a migration is fine |
| Two repeated failures, missing credentials, a denied action with no safe alternative, or no recommendation | Skip that task and its dependents; report |
| Unresolved high finding | Publish that pull request as a draft and say why |
| No documented check commands, or a plan file that does not print `VERIFIED` | End the run with a report |
| Merge of anything into the default branch, at any risk level | Never. Leave it for the user |

Denials. Read the reason and use the alternative it names. The same denial twice means skip that step and report it. Never reword a command to get the same effect past the guard.

Low RAM. A step was stopped by memory when its exit code says so (`wf_mem.py classify --exit N`), when its output says so (`out of memory`, `Cannot allocate memory`, `ENOMEM`, `heap out of memory`, `MemoryError`, `std::bad_alloc`, `Killed`, `paging file is too small`), or when Claude Code refuses or stops a shell because memory is low. Then:
1. Run `python3 ~/.claude/skills/wf-build/scripts/wf_mem.py wait --step <task or check id>`. Exit 0: go on. Exit 1: run it again. Exit 75: the limit is reached; skip the step and report it.
2. For the rest of the run use one worker at a time and the build tool's lowest parallelism (`-j1`, `--runInBand`, `--maxWorkers=1`, `-p 1`).
3. Rerun the stopped command, then every remaining step, since a killed step may have taken others down with it.
4. Only local checks and builds are rerun blindly. After a stopped push, pull request or anything else that leaves the machine, look at the remote state first (`git ls-remote`, `gh pr list --head <branch>`).

Pull requests. After the gates pass:
1. Choose the split: one pull request, or a stack of small ones that each pass the gates alone. Build each stacked branch on the one below it.
2. Commit, then push each branch with `git push -u <remote> <branch>`. No other push form is accepted.
3. Bottom first: check `gh pr list --head <branch>` (also before retrying a failed create), then `gh pr create --base <branch below, or the default branch> --head <branch>`. The body has the summary, the checks run, the decisions, anything skipped, and the stack in merge order. Add `--draft` for an unresolved high finding.
4. To update a stack, commit on the lowest branch that needs it, then merge each branch forward into the one above and push. Never rebase or amend a pushed branch. When the user squash-merges a lower pull request, merge the default branch forward into the next one.
5. Without a remote or a working `gh auth status`, leave the branches ready and report the missing step.

Final summary: decisions, skipped work, denials and memory reruns (counts from `python3 ~/.claude/skills/wf-build/scripts/wf_auto.py report`), and pull requests in merge order (bottom first).

## Merge
In auto mode, never merge. Otherwise R0/R1 may auto-merge only if configuration is complete, all gates pass, no protected files or shared contracts changed, no dependency/CI/infrastructure/auth/schema change exists, and the change is reversible. R2+ always requires human approval.

## Session hygiene
One large feature per orchestrator session. After integration and final gates, drain the follow-up fast lane while caches are warm, confirm state and telemetry are written, then end the session; start the next feature in a fresh one. Ejected follow-ups of this feature are the exception: when `parallelism.children` is above 0, offload them as child runs (Parallel child runs) instead of asking for a fresh session. Durable memory lives in git, repository docs and wf-build state files, never in conversation context or session memory: re-read contracts from the repository rather than relying on compaction, and compact only mid-feature when the active DAG would otherwise be lost. Carry cross-feature decisions in repository docs (CLAUDE.md, ADRs).

## Safety
Never expose secrets, credentials, production data, customer PII or private source to external APIs or logs. Do not read secret-bearing paths. Do not perform destructive production actions.

## Stop
Stop for missing contract, two repeated failures, scope expansion, unavailable credentials, unresolved high finding, destructive action, or human gate. Produce summary, acceptance status, changed files, commands, reviews, rollout, rollback, and remaining risks.
