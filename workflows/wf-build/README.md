# wf-build

A cost-aware orchestration workflow for Claude Code. An expensive model plans and integrates; cheaper models do bounded work in parallel; **deterministic commands (not model opinions) decide what passes**; an independent reviewer tries to break the result; risk level decides who approves the merge.

## Start it

From your project folder:

```text
claude --workflow wf-build          # starts Claude Code as wf-build-orchestrator
/wf-build Add rate limiting to the public API
```

`claude --workflow wf-build` runs `claude --agent wf-build-orchestrator` (extra arguments are passed on). The agent preloads the `wf-build` skill, and the skill refuses to run in any other agent, so always start here. To build a plan exported by wf-plan: `/wf-build --plan "<plan.json>" <feature title>`. Without the shell integration, use `python3 ~/.claude/scripts/claude-workflow.py wf-build`.

### Leave it running: `--auto`

```text
claude --workflow wf-build --auto
/wf-build Add rate limiting to the public API
```

Auto mode takes its own recommendations instead of asking, shows no permission prompts, waits and reruns work that low RAM stopped, and ends with one or more (stacked) open pull requests. It never merges and never pushes to the default branch. Harmful actions (forced pushes, hard resets, deletes outside the worktree, private files, production changes) are denied with a reason and the run carries on. Only sessions started with the flag change. **It is not a sandbox**: use a container or VM and branch protection for anything you care about. See [`docs/auto-mode.md`](docs/auto-mode.md).

> **Fail-closed by design.** If your repo doesn't document its real install/lint/test/build commands, the pipeline stops and asks you to add them. It never invents commands.

## The idea: fan out, then converge

Work fans out from one planner into parallel workers, then funnels back through verification and review into one decision.

```mermaid
flowchart TD
    T([Task]) --> O["<b>Orchestrator</b> · Opus<br/>spec, risk class, task DAG,<br/>frozen contracts"]
    O --> B1["Builder · Sonnet<br/>(worktree)"]
    O --> B2["Builder · Sonnet<br/>(worktree)"]
    O --> M1["Mechanical · Haiku<br/>procedural work"]
    B1 --> V1{{"verifier<br/>command"}}
    B2 --> V2{{"verifier<br/>command"}}
    M1 --> V3{{"verifier<br/>command"}}
    V1 --> I["<b>Integrate</b> · Orchestrator"]
    V2 --> I
    V3 --> I
    I --> G{{"Full gates<br/>format · lint · types · tests · build · security"}}
    G --> R["<b>Reviewer</b> · Sonnet high<br/>tries to falsify (R2+ only)"]
    R --> D{"Risk?"}
    D -- "R0 / R1" --> AM([Auto-merge])
    D -- "R2+" --> HM([Human approval])
    R -. "non-blocking findings" .-> F[("Follow-up<br/>backlog")]
```

The same flow as plain text, for terminals and editors without Mermaid rendering:

```text
                         +------------------+
                         |       TASK       |
                         +--------+---------+
                                  |
                    +-------------v--------------+
        PLAN        |  ORCHESTRATOR (Opus)       |   <- judgment lives here
     (narrow top)   |  spec, risk class, task    |
                    |  DAG, frozen contracts     |
                    +------+------+------+-------+
                           |      |      |
              +------------+      |      +------------+
              |                   |                   |
       +------v-------+   +-------v------+   +--------v-------+
 FAN   | BUILDER      |   | BUILDER      |   | MECHANICAL     |  <- parallel,
 OUT   | Sonnet       |   | Sonnet       |   | Haiku          |     isolated
       | own worktree |   | own worktree |   | exact recipe   |     write paths
       +------+-------+   +-------+------+   +--------+-------+
              |                   |                   |
       +------v-------+   +-------v------+   +--------v-------+
 VERIFY| verifier cmd |   | verifier cmd |   | verifier cmd   |  <- commands decide,
       | pass / fail  |   | pass / fail  |   | pass / fail    |     not worker claims
       +------+-------+   +-------+------+   +--------+-------+
              |                   |                   |
              +------------+      |      +------------+
                           |      |      |
                    +------v------v------v-------+
        INTEGRATE   |  ORCHESTRATOR merges work, |
     (narrow again) |  resolves conflicts, runs  |
                    |  FULL GATES: format, lint, |
                    |  types, tests, build, scan |
                    +-------------+--------------+
                                  |
                    +-------------v--------------+
        REVIEW      |  REVIEWER (Sonnet, high)   |   R2+ only; R0/R1 rely
                    |  tries to falsify the diff |   on the gates
                    +------+--------------+------+
                           |              |
          blocking finding |              | non-blocking findings
          -> REPAIR, then  |              v
          review again     |        +-----+-----------+
                           |        | FOLLOW-UP       |  drained later in
                           |        | BACKLOG         |  the fast lane
                           |        +-----------------+
                    +------v---------------------+
        DECIDE      |  risk level?               |
                    +------+--------------+------+
                           |              |
                       R0 / R1           R2+
                           |              |
                  +--------v----+   +-----v--------------+
                  | AUTO-MERGE  |   | HUMAN APPROVAL     |
                  | (gates pass,|   | required before    |
                  | no protected|   | merge              |
                  | paths)      |   +--------------------+
                  +-------------+
```

Principles, in priority order: **deterministic program > mechanical (Haiku) > builder (Sonnet) > orchestrator (Opus)**. Ambiguity and integration stay with the orchestrator; only bounded, independently verifiable work is parallelized.

## Cast

| Role | Default model / effort | Job | Writes code? |
|---|---|---|---|
| Orchestrator | Opus / medium | Requirements, task DAG, contracts, routing, integration, repair, merge decision | Integration only |
| Builder | Sonnet / medium | One bounded task with a stable contract and local verifier; runs in an isolated git worktree | Yes |
| Mechanical | Haiku / low | Procedural, reversible work with an exact procedure and verifier (renames, codegen, config) | Yes |
| Explorer | Haiku / medium | Read-only repo mapping before planning | No |
| Reviewer | Sonnet / high (plan mode) | Adversarial review for correctness, security, data, concurrency, test quality | No |

Limits (in `routing.json`): max 3 builders, 4 mechanicals, 5 subagents total per run, and `children: 0` parallel child runs (off; see Parallel child runs).

## State machine

```mermaid
stateDiagram-v2
    [*] --> INTAKE
    INTAKE --> DISCOVER: contract found
    INTAKE --> [*]: commands missing → ask user (fail closed)
    DISCOVER --> SPECIFY
    SPECIFY --> PLAN
    PLAN --> APPROVAL: R2+ or ambiguous
    PLAN --> EXECUTE_DAG: R0/R1
    APPROVAL --> EXECUTE_DAG
    EXECUTE_DAG --> INTEGRATE: every task verified
    INTEGRATE --> REVIEW
    REVIEW --> REPAIR: blocking finding
    REPAIR --> REVIEW
    REVIEW --> FINAL_GATE
    FINAL_GATE --> MERGE_DECISION
    MERGE_DECISION --> [*]
```

Stop conditions: missing contract, two repeated failures, scope expansion, unavailable credentials, unresolved high finding, destructive action, or a human gate.

## Risk and approval

| Risk | Meaning | Merge |
|---|---|---|
| R0 | Docs, cosmetic | Auto-merge after all gates pass |
| R1 | Isolated code | Auto-merge after all gates pass, no protected paths touched |
| R2 | API, shared package, cache, queue | **Human approval** |
| R3 | Auth, schema, payments, infrastructure | **Human approval** |
| R4 | Production mutation, destructive, secret policy | **Human approval** |

## Lanes

```mermaid
flowchart LR
    X{"What is the change?"}
    X -->|"a command does it<br/>(formatter, codemod)"| P["Run the command<br/>no agent"]
    X -->|"trivial, single-file"| DL["<b>Direct lane</b><br/>claude --model haiku"]
    X -->|"captured R0/R1 cleanup<br/>with deterministic verifier"| FL["<b>Follow-up fast lane</b><br/>batched 3-5, Haiku/Sonnet-low"]
    X -->|"substantive, multi-file"| FD["<b>Full workflow</b><br/>claude --workflow wf-build"]
```

**Follow-up fast lane.** Reviewers find nice-to-have cleanups. Instead of fixing them inline or leaving them as prose, the orchestrator records each as a complete task packet (`wf_build.py followup-add`) while context is hot. After the main run, qualifying packets (R0/R1, verifier fully covers the change, no protected path or shared contract) are drained in batches of 3-5 with no re-planning. Anything that fails qualification, or fails verification twice, is ejected to the full wf-build workflow.

See [`docs/WHEN-TO-USE.md`](docs/WHEN-TO-USE.md) for the full decision guide and [`docs/model-economics.md`](docs/model-economics.md) for the cost/quality rationale (estimates, not benchmarks).


## Parallel child runs (opt-in)

When the fast lane ejects follow-ups to the full workflow, the orchestrator used to ask you to start a fresh session for them. With `parallelism.children` above 0 in `~/.claude/wf-build/routing.json`, it offers to run them as **child wf-build orchestrators** with fresh context instead:

1. `wf_parallel.py propose` groups the ejected follow-ups by overlapping owned paths into children; you approve the whole batch once.
2. A detached supervisor (`wf_parallel.py run`) starts at most `children` headless children at once, each in its own git worktree, branch (`wf-build/child-<id>`) and state dir (`WF_BUILD_STATE_DIR`). Children cannot start children.
3. When a child finishes, the supervisor checks it (green `result.json`, clean worktree, commits ahead of its base, checks pass again) and classifies it under the Merge rule. Green R0/R1 children that stay inside their owned paths and touch no protected or forbidden path are merged serially into an integration branch (`wf-build/integration-<run>`) in a separate worktree, re-checked before the merge is committed, and abandoned if the checks fail.
4. `wf_parallel.py apply` merges the integration branch into your branch when its tracked tree is clean. Anything R2+, out of scope or touching a protected path waits for one approval each (`approve <id>`); failed or conflicting children keep their branch and worktree and the orchestrator asks you what to do.

It ships with `children: 0`, which keeps today's behavior exactly. Recommended value: `2`, once the manual check below passes on your machine. Each child is a full Opus orchestrator with its own builders, so cost scales with the number of children. Contracts: [`docs/parallel-children.md`](docs/parallel-children.md).

**Child launch (C7).** `claude -p "<prompt>" --agent wf-build-orchestrator --permission-mode acceptEdits --allowedTools "Bash(git add:*)" "Bash(git commit:*)" "Bash(git status:*)" "Bash(git diff:*)" "Bash(git log:*)" "Bash(python3 ~/.claude/skills/wf-build/scripts/wf_build.py:*)" "Bash(<check>:*)"... --no-session-persistence --output-format json`, run in the child worktree. There is never a permission bypass, and the policy hook still loads in every child. Spike result (Windows, Claude Code 2.1.332): a headless child edited, checked and committed with only these flags. Allow rules need the `:*` prefix form, and compound commands (`a; b`) are denied, so children run single commands. A denied command does not hang the child; the supervisor's own re-check catches the gap.

**Outside the hook.** The supervisor is a plain Python process, so the policy hook does not see its git calls. They go through one helper with a fixed set (`worktree add/remove/prune`, `merge` including `--no-commit` and `--abort`, `commit`, `restore` (only in the supervisor's own integration worktree), `rev-parse`, `rev-list`, `status`, `diff`, `log`, `branch` create or `-d`, `symbolic-ref`) that refuses force, hard resets, `checkout`, `clean` and every remote command; a test pins the set. The gate classifies a child's diff (renames counted on both sides, `CLAUDE.md`, `.claude/**` and `.github/**` always protected) before it runs any of the child's code, merges without committing until the checks pass, and pins the evaluated commit. `start`, `approve` and `abort` are under `ask` in the settings, so each raises a permission prompt.

**Recovery.** `wf_parallel.py status` shows each child and restarts a dead supervisor. `wf_parallel.py abort` stops children, removes clean worktrees (dirty ones are kept and listed), keeps every branch, and returns offloaded follow-ups to `ejected`. Leftovers can be cleared with `git worktree prune`. Child logs and results are in `~/.claude/wf-build/state/<project>-<hash>/children/<id>/`.

**Manual check before enabling (Windows and POSIX).** With `children: 2` in a scratch repo that has `affected`/`unit` commands in its CLAUDE.md `wf_build` block: eject three follow-ups (one R1 inside its owned paths, one whose packet is R1 but whose fix needs a protected path, one that will conflict with another child), ask the orchestrator to finish the feature, and confirm: one batch approval prompt (AC1); never more than 2 children running (`status`); the R1 child applied without a prompt (AC4); one approval prompt with a diff summary for the protected-path child (AC8); one question for the conflicting child, whose branch and worktree are kept (AC5). Set `children` back to 0 to disable.

## Safety

- A `PreToolUse` hook blocks a short list of destructive or exfiltration-prone operations (forced pushes, hard resets, infrastructure apply/destroy, cluster deletes, dropping databases, piping downloads into a shell) and reads or writes of secret-bearing paths (dotenv files, SSH keys, credential and private-key files). The exact patterns are in `payload/hooks/wf-build-policy.py`.
- Hook telemetry is metadata only (time, phase, tool name, success); never prompts, source, arguments, or output.
- State is scoped per project root under `~/.claude/wf-build/state/<project>-<hash>/`; worktrees of the same repo share it, except child runs, which get their own dir through `WF_BUILD_STATE_DIR`. Writes are locked (OS file locks, released if a holder dies, plus atomic replace), so concurrent runs in one repo do not lose updates.
- No static hook can catch everything. Treat it as a backstop, not a sandbox. Note the hook scans the whole tool input, so it can also block *writing about* those operations (this README had to be reworded to get past it).

## What gets installed

| Repo path | Installed to `~/.claude/` | Purpose |
|---|---|---|
| `payload/agents/wf-build-*.md` | `agents/` | The orchestrator and its four helper agents |
| `payload/skills/wf-build/` | `skills/wf-build/` | `/wf-build` skill, `assets/` templates, `scripts/wf_build.py` (state CLI: `init`, `add-task`, `ready`, `result`, `approve`, `status`, `followup-*`, `child-result`) , `scripts/wf_parallel.py` (child runs), `scripts/wf_mem.py` (low-RAM waits) and `scripts/wf_auto.py` (auto mode counts) |
| `payload/hooks/wf-build-policy.py` | `hooks/` | Safety and audit hook |
| `payload/hooks/wf-build-auto.py` | `hooks/` | Auto mode guard: denies harmful actions, answers prompts |
| `payload/wf-build/auto-settings.json` | `wf-build/` | Settings loaded only by `--auto` sessions |
| `payload/wf-build/routing.json` | `wf-build/` | Model routing, budgets, approval policy |
| `docs/`, `README.md`, `workflow.json`, `MANIFEST.json` | `wf-build/` | Decision guide, economics, evaluation plan, this guide, install record |
| `payload/settings.fragment.json` | merged into `settings.json` | Permissions, env, hooks |

State lives in `~/.claude/wf-build/state/` and is never removed by the installer.

Routing policy lives in `routing.json`; tune models, effort, and limits there. When docs and `routing.json` disagree, `routing.json` wins.

## Validation

Run the same tasks with a single-Opus baseline and with wf-build and compare; see [`docs/evaluation/README.md`](docs/evaluation/README.md).

## Install, verify, uninstall

From the repository root:

```sh
python3 install.py wf-build --dry-run   # preview every change
python3 install.py wf-build             # install or update
python3 install.py --shell                      # once: enables `claude --workflow <name>`
python3 ~/.claude/skills/wf-build/scripts/wf_build.py status
python3 install.py wf-build --uninstall # remove (state/ and edited files are kept)
```

Maintainers: after changing anything here, run `python3 tools/update_manifest.py` and `python3 tools/check.py wf-build` (which runs every `tests/*.py`).
