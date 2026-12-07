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

If the user specifies `(harness, model, effort)` directly, honor it without
substituting another model.

## 2. Session Review Frequencies

Confirm one mode at Gate 1 (configurable per session):

| Mode | When independent review runs | `review-package` range |
| :--- | :--- | :--- |
| `per-task` | After verifying each implementation, before recording task completion | `TASK_BASE..HEAD` |
| `per-group` | After each agreed group of tasks (e.g., Tasks 1–2, Tasks 3–4) | `GROUP_BASE..HEAD` |
| `final-only` | Once after all planned tasks complete | `MERGE_BASE..HEAD` |

In all three modes, independent review runs in `read-only` access mode using
Superpowers' `task-reviewer-prompt.md` or `code-reviewer.md` plus the generated
`review-package` diff file. The approved frequency takes precedence over the
original per-task and final review schedule while hybrid mode is active.

- In `per-task`, record canonical completion after implementation verification
  and human resolution of any review findings for that task.
- In `per-group` and `final-only`, record canonical task completion after
  implementation verification. At the approved review boundary, review the full
  range and apply Gate 2 before proceeding past that boundary.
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
3. Present the proposed `review_frequency` (and task groupings if `per-group`).
4. Wait for explicit human approval before creating/starting implementation tasks.

Record the approved routing matrix and `review_frequency` in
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
- `delegate-cli` returns `ok: false` (`failed`, `timeout`, `permission_blocked`,
  `blocked_recursion`, `invalid_output`, `missing_binary`, `invalid_args`).
- A worker reports `BLOCKED` or `NEEDS_CONTEXT`.
- A worker reports `DONE_WITH_CONCERNS` involving correctness or scope ambiguity.

Before yielding to the human, record an open `Gate 3 Pause` in
`<workspace>/hybrid-session.md` with the blocked scope, worker status, exact
diagnostic, log path when available, and the requirement for explicit human
authorization to proceed. Record the human decision in the same file before
closing the pause and follow only the authorized action.

## 4. Three-Level Completion Verification

Never equate `exit_code == 0` (or even `delegate-cli` `ok: true`) with task
completion. Evaluate three distinct layers:

1. **Process success (`process_ok`):** checked by `delegate-cli` (launched, no
   timeout, exited `0`).
2. **Valid agent response (`agent_response_ok`):** checked by `delegate-cli`
   (valid structured envelope/JSONL, non-empty response, zero permission
   soft-denials).
3. **Effective task completion:** checked by **you (the controller)** by
   verifying `task-N-report.md`, actual `git status` / `git diff` / commits in
   the worktree, and concrete test evidence before recording `Task <N>: complete`
   in `<workspace>/progress.md`.

## 5. Resumption Protocol

When resuming a plan in either Codex or Antigravity:
1. Resolve `<workspace>` with Superpowers' `sdd-workspace PLAN_FILE`.
2. Read `<workspace>/progress.md` and `git log` to identify already completed
   tasks (`Task <N>: complete ...`) — never redo them.
3. Read `<workspace>/hybrid-session.md` if present to restore the approved
   routing table, `review_frequency`, review boundaries, and open gates.
4. If a `Gate 3 Pause` is open, surface the saved diagnostic and wait for
   explicit human authorization before choosing a next task or re-dispatching.
   A request to resume the plan alone does not authorize retrying a blocked move.
5. If `Pending Review Triage` is open, resume directly at Gate 2. Otherwise,
   check for a due review boundary before selecting the next task.
