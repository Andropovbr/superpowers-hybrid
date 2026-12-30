# Routing, Review Frequencies, and Human Gates

## 1. Dynamic Model Discovery (Zero Hardcoded Models)

Never hardcode or guess model IDs from memory. Before proposing a routing table:

- **Antigravity models:** run `agy models` (or in an Antigravity session, inspect
  available models via `swarm` `models` with `all: true`).
- **Codex models:** inspect the active session's native `spawn_agent` allowlist
  when running in Codex; when running outside Codex, inspect
  `${CODEX_HOME:-$HOME/.codex}/models_cache.json` as a best-effort catalog if
  readable, or accept the user-supplied identifier explicitly marked as
  `unverified`.
- **Claude models:** Claude Code has no listing command. In a Claude Code session,
  use the family aliases offered by the `Agent` tool's `model` parameter. From
  another harness, use an alias supplied by the user. Accept a full model ID only
  when the user supplies it, and mark it `unverified` in the routing table.
  `delegate-cli` takes either form and reports the served model in `observed_model`.
- **opencode models:** run `opencode models`, which lists `provider/model` IDs for the
  configured providers. Effort is a per-model `#variant` that the CLI does not list,
  so mark a variant `unverified` unless the user supplies it.

If the user specifies `(harness, model, effort)` directly, honor it without
substituting another model.

## 2. Session Review Frequencies

Confirm one mode at Gate 1 (configurable per session):

| Mode | When independent review runs | `review-package` range |
| :--- | :--- | :--- |
| `per-task` | After the controller commits each verified implementation, before recording task completion | `TASK_BASE..HEAD` |
| `per-group` | After each agreed group of tasks (e.g., Tasks 1–2, Tasks 3–4) | `GROUP_BASE..HEAD` |
| `final-only` | Once after all planned tasks complete | `MERGE_BASE..HEAD` |

In all three modes, independent review runs in `read-only` access mode using
Superpowers' `task-reviewer-prompt.md` or `code-reviewer.md` plus the generated
`review-package` diff file. The approved frequency takes precedence over the
original per-task and final review schedule while hybrid mode is active.

- In `per-task`, record canonical completion after the controller commits the
  verified implementation and the human resolves any review findings for that task.
- In `per-group` and `final-only`, record canonical task completion after
  the controller commits the verified implementation. At the approved review
  boundary, review the full range and apply Gate 2 before proceeding past it.
- Keep the review boundary and its pending or resolved state in
  `hybrid-session.md` so resumption neither skips a due review nor repeats a
  resolved one. Use canonical `Task <N>: complete (...)` lines for verified work.
  Add review state only to the hybrid file.

## 3. The Three Human Gates

### Gate 1 — Pre-Implementation Approval
After `writing-plans` saves the plan:
1. Present the plan link.
2. Present the proposed (or user-supplied) routing matrix:
   `Phase / Task | Harness | Model | Effort | Access | Transport`
   Verify that the proposed transport can enforce the requested access. Prefer
   native delegation in the same harness when it meets that requirement. If
   native delegation cannot meet it, propose the CLI route, including for the
   same harness. If neither route can meet it, pause for a human decision.
   When a route has a fallback chain, list every candidate in order and the
   `on_quota` mode. The access must be enforceable for every candidate.
   Check Git metadata against the effective writable roots for writers,
   including any extra directories. Record any relevant credential
   inheritance and MCP limits using the [CLI isolation guidance](cli-contract.md#sandbox-and-isolation-caveat).
3. Present the proposed `review_frequency` (and task groupings if `per-group`).
4. Wait for explicit human approval before creating/starting implementation tasks.

Record the approved routing matrix, fallback chains, `on_quota`, and
`review_frequency` in
`<workspace>/hybrid-session.md` (not in `progress.md`).

### Gate 2 — Post-Review Human Triage
Whenever an independent review finishes:
1. **Stop immediately** — do not edit files or dispatch any fix worker.
2. Record the pending findings in `<workspace>/hybrid-session.md` under
   `Pending Review Triage`.
3. Present all findings grouped by severity with stable IDs (`F1`, `F2`, ...),
   file/line references, and a one-line summary.
4. Ask the human which findings to fix, which to defer/ignore, and whether to
   keep or change `(harness, model, effort)` for the approved fixes.
5. Dispatch fixes **only** for human-selected findings, as fresh artifact-backed
   invocations referencing the brief, prior report, and selected finding IDs.
6. Run a follow-up review only if explicitly requested or approved by the human.

### Gate 3 — Failures, Blockers, and Permission Denials
Stop immediately and report diagnostics (never retry, fallback, or escalate) if:
- `delegate-cli` or `delegate-chain` returns `ok: false` (`failed`, `timeout`, `permission_blocked`,
  `blocked_recursion`, `invalid_output`, `missing_binary`, `invalid_args`,
  `quota_exhausted`).
- A worker reports `BLOCKED` or `NEEDS_CONTEXT`.
- A worker reports `DONE_WITH_CONCERNS` involving correctness or scope ambiguity.

The approved quota fallback happens inside `delegate-chain`, before it returns. For a
returned `quota_exhausted`, report `attempts` and handle `chain_stop`:

- `ask`: present the limit, its reset time, and `next_candidate`. Once the human
  authorizes that candidate, run `delegate-chain` again with the approved chain
  starting there, and new output and log files.
- `partial_edits`: list `changed_paths` and leave the worktree as it is. The human
  decides whether to keep, finish, or discard the edits. Never reset or clean them
  without that decision.
- `tree_not_at_base` or `unverifiable_tree`: explain why another writer could not
  start safely, and wait for the human decision.
- `chain_exhausted`: report each candidate's reset time. No candidate is left.

Before yielding to the human, record an open `Gate 3 Pause` in
`<workspace>/hybrid-session.md` with the blocked scope, worker status, exact
diagnostic, log path when available, and the requirement for explicit human
authorization to proceed. Record the human decision in the same file before
closing the pause and follow only the authorized action.

### Quota fallback chains

A chain is an ordered list of `(harness, model, effort)` for one step. The optional
`fallback_chains` config has the keys `brainstorm`, `plan`, `implement`, and `review`.
For each step and setting, the session overrides the project, which overrides the
global config.

- **Approval:** config is a proposal. Present the chains at Gate 1. For a step that
  runs before Gate 1, present its chain and wait for approval before dispatch. For
  fixes, the human approves the chain at Gate 2.
- **`on_quota`:** `ask` is the default. It stops at the first limit, even a temporary
  one, and returns `next_candidate` for the human to authorize. `auto` continues along the chain. Use `auto` only when the user's config or
  message sets it; never choose it yourself.
- **Dispatch:** pass the approved chain with one `--candidate` per entry and the
  approved `--on-quota`, so a later config edit cannot change the route. With
  `workspace-write`, also pass the recorded `BASE` in `--base`.
- **Only quota moves the chain:** `failed`, `timeout`, `permission_blocked`, and every
  other error stop it. An `agy` limit reported as `failed` stops it too.
- **Writers:** the next writer starts only if the attempt changed nothing and the tree
  matches `BASE`. Commit or resolve earlier work before dispatching the chain.
- **Native delegation has no chain:** a limit on a native subagent stops at Gate 3.
  To use a chain with the controller's own harness, propose `delegate-chain` as the
  transport. A chain cannot help when the controller itself reaches its limit.
- **Reporting:** after every run, name the candidate that did the work and any that
  were limited or skipped. Record them in `<workspace>/hybrid-session.md`.

### Claude Code native subagents

- **Model:** the `Agent` tool's `model` parameter takes an alias. A full model ID
  needs a subagent definition (`~/.claude/agents/` or `.claude/agents/`) with that
  ID in its `model` field; propose creating one at Gate 1. An alias from the same
  family as the controller's model runs the controller's version, so show that in
  the routing table.
- **Overrides:** `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` replaces the requested model
  and `CLAUDE_CODE_EFFORT_LEVEL` replaces the requested effort. If either is set,
  report it at Gate 1 because the approved route would not be honored.
- **Read-only:** use a subagent definition whose `tools` field lists only `Read`,
  `Grep`, and `Glob`. The built-in `Explore` and `Plan` types keep `Bash`, so they
  do not establish read-only access.
- **Workspace-write:** subagents run under the session's permission mode. Show that
  mode in the routing table.
- **Nested delegation:** omit `Agent` from `tools`, or add it to `disallowedTools`.
  With a built-in type that keeps `Agent`, only the mandatory prompt clause applies;
  state that limit in the routing line.

### opencode native subagents

- **Model:** pass `model` to the `subagent` tool as `provider/model`, or
  `provider/model#variant` for an approved effort. Without it the child uses its
  agent's model or the session's.
- **Read-only:** use the `hybrid-reader` agent that the installer links into
  `${XDG_CONFIG_HOME:-~/.config}/opencode/agents/`. It denies every action, then allows only `read`,
  `glob`, and `grep`, and denies `external_directory` and `.env` files. opencode's
  permission rules enforce this, not the OS. A project's `.opencode/agents/` can
  replace an agent with the same ID, so at Gate 1 run `opencode debug agents` and
  confirm that `hybrid-reader` still ends with those rules. The built-in `explore`
  keeps `shell` and `general` allows everything, so neither is read-only.
- **Workspace-write:** opencode has no OS sandbox, so a native child's `shell` can
  write outside the worktree. Route writers through `delegate-cli` with `--harness
  opencode`, which contains the worker with `bwrap`. Use a native writer only if the
  human accepts that limit at Gate 1, and name it in the routing line.
- **Nested delegation:** `hybrid-reader` denies `subagent`. Any other agent needs a
  `subagent` deny rule; otherwise only the mandatory prompt clause applies.
- **Results:** a child always runs in the background. Its result arrives as a
  `<background-result kind="subagent">` message. Wait for it; do not poll.

### Background dispatch record

Claude Code stops waiting for a foreground shell command after at most 10 minutes
by default, the same as the adapter's default `--timeout`. There, start
`delegate-cli` with `run_in_background: true`. opencode's `shell` tool waits 2 minutes
by default; start `delegate-cli` there with `background: true`. On any host, use the background when
the timeout can exceed the foreground limit. `delegate-chain` applies `--timeout` to
each attempt, so run it in the background: the total can be several times longer.

Follow this order for every dispatch, before launching and after it ends:

1. Add the entry below to `<workspace>/hybrid-session.md`, under its own
   `Background Dispatch: <step>` heading. Every field is required. Use new output, log, and envelope files for each dispatch.
2. Print its `routing` line in a message to the human.
3. Launch the command with `stdout` redirected to the envelope file, so the result
   survives the session.
4. When the command ends, read the envelope and change the status to `finished` before
   anything else. This applies to every step, including a review that leads to Gate 2.

```markdown
- routing: <scope> -> <harness> / <model> / <effort> / <access> via <transport>
- status: running
- base: <BASE commit, or "read-only">
- started: <time>, timeout <seconds>
- files: <prompt>, <output>, <log>, <envelope>
```

Keep one `running` entry per scope and let no other writer use its worktree.

### Steps before the plan exists

`sdd-workspace` needs a plan file, so a delegated brainstorm or plan step has no
Superpowers workspace yet. Until the plan is saved:

1. Use `.superpowers/hybrid/<date>-<topic>/` at the repository root as `<workspace>`,
   with the same `prompts/`, `outputs/`, `logs/`, and `hybrid-session.md`.
2. Create `.superpowers/hybrid/.gitignore` containing only `*` if it does not exist, and
   confirm that `git status --short` does not list the directory. Untracked files would
   stop a later quota fallback in `workspace-write`.
3. Once the plan is saved, resolve the Superpowers workspace and continue in its
   `hybrid-session.md`. Copy the approved routes and decisions, and record the absolute
   path of the earlier directory. Leave the files there.

## 4. Three-Level Completion Verification

Never equate `exit_code == 0` (or even `delegate-cli` `ok: true`) with task
completion. Evaluate three distinct layers:

1. **Process success (`process_ok`):** checked by `delegate-cli` (launched, no
   timeout, exited `0`).
2. **Valid agent response (`agent_response_ok`):** checked by `delegate-cli`
   (valid structured envelope/JSONL, non-empty response, zero permission
   soft-denials).
3. **Effective task completion:** checked by the controller through the
   implementation handoff below and any review required by the approved
   frequency before recording `Task <N>: complete` in `progress.md`.

### Controller Git handoff

1. Establish the Superpowers worktree and record its current `HEAD` as `BASE`
   before dispatch (or as `FIX_BASE` before an approved fix). Save the scope,
   worktree, base and expected report path in `hybrid-session.md`.
2. Pass the existing task brief and report path. In each delegated implementation
   or fix prompt, explicitly assign plan and template Git writes to the
   controller. The implementer edits files, runs the required tests, and reports
   status, files changed and test evidence in `task-N-report.md`. Replace the
   template's commit-SHA field with changed files. Tell the implementer to leave
   the changes in the worktree without staging or committing them.
3. The controller checks the report, actual diff including new files, and test
   evidence. If verification fails or the controller cannot perform the required
   Git operations with its existing permissions, stop at Gate 3.
4. The controller stages only the verified task changes, commits them, and
   records the resulting `HEAD` in the handoff. Use the existing
   `review-package` on the committed range at the scheduled boundary. The script
   rejects empty ranges and cannot include uncommitted changes. In a follow-up
   review approved by the human, use the controller's committed `FIX_BASE..HEAD`.

## 5. Resumption Protocol

When resuming a plan in any supported controller:
1. Resolve `<workspace>` with Superpowers' `sdd-workspace PLAN_FILE`. If there is no
   plan yet, use the matching directory in `.superpowers/hybrid/`.
2. Read `<workspace>/progress.md` and `git log` to identify already completed
   tasks (`Task <N>: complete ...`) — never redo them.
3. Read `<workspace>/hybrid-session.md` if present to restore the approved
   routing, review boundaries, open gates, background dispatches, and any
   implementation handoff.
4. Resolve every `Background Dispatch` still marked `running` before choosing
   other work. Never dispatch the same scope again while one is unresolved:
   - Envelope file holds complete JSON: mark it `finished` and process the result.
   - No complete envelope, but a `delegate-cli` or `delegate-chain` process with the
     recorded `--log-file` is alive: wait for it.
   - Neither: the outcome is unknown. Open a `Gate 3 Pause` with the recorded
     paths and the current worktree status.
5. If a `Gate 3 Pause` is open, surface the saved diagnostic and wait for
   explicit human authorization before choosing a next task or re-dispatching.
   A request to resume the plan alone does not authorize retrying a blocked move.
6. Reconcile any recorded handoff against the report, worktree, and Git
   history. If the verified changes are still uncommitted, finish the controller
   handoff. If the controller's commit is already present, use its range for
   the remaining review or ledger step. Pause for human direction if the work
   or commit cannot be attributed to the recorded scope.
7. If `Pending Review Triage` is open, resume directly at Gate 2. Otherwise,
   check for a due review boundary before selecting the next task.
