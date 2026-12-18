---
name: superpowers-hybrid
description: >-
  Explicit opt-in multi-harness delegation layer complementing Superpowers across
  Codex, Antigravity, Claude Code, and opencode with human approval gates. Use ONLY when
  the user explicitly invokes superpowers-hybrid or requests hybrid delegation
  between these harnesses. Do not trigger automatically for ordinary tasks or
  standard Superpowers sessions.
disable-model-invocation: true
---

# Superpowers Hybrid (V1)

Minimal complementary layer over an untouched Superpowers installation. Superpowers
continues to own brainstorming, planning, git worktrees, TDD, briefs, review
packages, verification, and the canonical progress ledger. This skill adds only:

1. Routing between **Codex**, **Antigravity (`agy`)**, **Claude Code**, and
   **opencode**. Any of them can be the controller, and `delegate-cli` can launch any
   of them as a worker.
2. Explicit human gates before implementation, after review, and on errors.
3. Clean cross-harness execution via the shared `delegate-cli` adapter, and quota
   fallback along a human-approved chain via `delegate-chain`.

## 1. Activation, Precedence, and Config

Read optional preferences in order (higher overrides lower; missing files are normal):

1. **Session prompt** (highest precedence, including `superpowers-hybrid off` or `on`)
2. **Project config (optional):** `<repo-root>/.superpowers-hybrid.json`
3. **Global config (optional):** `${XDG_CONFIG_HOME:-$HOME/.config}/superpowers-hybrid/config.json`

If `superpowers-hybrid off` is requested in session, or config sets `"enabled": false`
without an explicit session override, **stop using this skill immediately** and let
Superpowers operate in its standard mode without interference.

Never modify Superpowers files. Invoke Superpowers scripts (`sdd-workspace`,
`task-brief`, `review-package`) through the active Superpowers skill's own paths.

## 2. Nominal Overrides Over Superpowers Loops

Because user/session instructions take precedence under `using-superpowers`, while
this skill is active you **MUST override**:

- `subagent-driven-development` `Continuous execution`, `Rulings, not stalls`,
  `references/fix-loop.md`, `references/handling-reports.md` (auto-escalation),
  and `references/final-review.md` (automatic fix wave).
- `executing-plans` `Continuous execution` and automatic final-review fix passes.
- The original per-task and final review schedule. Follow the frequency approved
  at Gate 1 and the ledger rules in [routing-and-gates.md](references/routing-and-gates.md).
- Automatic `Model Selection` whenever the user supplies or approves an explicit
  routing table.
- The delegated implementer template's commit step and commit-SHA report field.
  The controller owns Git writes for implementation and approved fixes. Apply the
  handoff in [routing-and-gates.md](references/routing-and-gates.md) to both
  native and external implementers.

**Hard prohibitions (never violate):**
- Never run automatic retries, fallback routing, automatic fix-loops, or automatic
  model escalations. The only exception is `quota_exhausted`, handled inside
  `delegate-chain`, along the chain and `on_quota` mode that the human approved.
  Every result that `delegate-chain` returns with `ok: false` still stops at Gate 3.
- Never allow delegated workers to spawn subagents or call `delegate-cli`, `delegate-chain`,
  `codex`, `agy`, `claude`, or `opencode` unless the user explicitly authorizes nested
  delegation.

## 3. Routing, Review Frequency, and Human Gates

Read [routing-and-gates.md](references/routing-and-gates.md) before Gate 1 and
follow its rules for:

- Dynamic model discovery (never hardcode model IDs).
- Presenting the routing table `(phase/task -> harness, model, effort)` and
  session review frequency (`per-task`, `per-group`, or `final-only`).
- **Gate 1:** Wait for explicit human approval of the plan, routing table, any
  fallback chains with their `on_quota` mode, and review frequency before any
  implementation starts.
- **Gate 2:** After every independent review, stop before editing any code,
  present numbered findings (`F1`, `F2`, ...), and wait for human selection of
  which items to fix and with which `(harness, model, effort)`.
- **Gate 3:** On any worker failure, `BLOCKED`, `NEEDS_CONTEXT`, timeout, or
  `permission_blocked`, record the blocked scope and exact diagnostics in
  `<workspace>/hybrid-session.md`. Stop and wait for explicit human authorization
  to proceed, including after resumption.

## 4. Hybrid Dispatch Rules

At Gate 1, verify the available permission controls for each proposed route.
Before every dispatch, including reviews and fixes, print one visible routing line naming the scope, target
harness, model, effort, verified access mode, and transport (`native`,
`delegate-cli`, or `delegate-chain`). For a chain, name every candidate in order and
the `on_quota` mode. Include any limits of the permission controls.

- **Same harness as controller:** Prefer native delegation when its effective
  permissions satisfy the requested access. A prompt instruction by itself
  cannot establish filesystem isolation.
  - In **Codex**: use `spawn_agent` with `fork_turns: "none"`, explicit
    `model`, and explicit `reasoning_effort`.
  - In **Antigravity**: use native `swarm` (`action: "add"`) when exact model
    selection is needed, or `invoke_subagent` only when a generic tier suffices.
  - In **Claude Code**: use the `Agent` tool with a fresh (non-fork) subagent, an
    explicit `model` alias, and `effort` when the approved route sets one. Follow
    "Claude Code native subagents" in
    [routing-and-gates.md](references/routing-and-gates.md) for full model IDs,
    overrides, and restricting access with `tools`.
  - In **opencode**: use the `subagent` tool with an agent whose permissions match
    the access, and an explicit `model` (`provider/model`, plus `#variant` when the
    approved route sets one). Follow "opencode native subagents" in
    [routing-and-gates.md](references/routing-and-gates.md). Native subagents have
    no OS sandbox, so `workspace-write` goes through `delegate-cli`.
  - If native permissions cannot be verified or are insufficient, propose
    `delegate-cli` for the same harness as part of the approved routing.
- **Other harness (cross-harness) or approved same-harness CLI route:**
  - Read [cli-contract.md](references/cli-contract.md) and invoke `delegate-cli`
    from `PATH` (independent execution, no `--resume`).
  - When the approved route has a fallback chain, invoke `delegate-chain` instead,
    following "Quota fallback chains" in
    [routing-and-gates.md](references/routing-and-gates.md).
  - Keep raw logs in `<workspace>/logs/` and read only the compact JSON envelope
    plus the clean output or task report file.
  - Run calls that can outlast the host's foreground command limit in the
    background, after writing the "Background dispatch record" described in
    [routing-and-gates.md](references/routing-and-gates.md).
- If no available route satisfies the requested permissions, surface the
  limitation and wait for the human to decide. Changes to approved routing
  require human approval before dispatch.
- **Mandatory prompt clause for every worker (native or external):**
  Include an explicit instruction prohibiting subagent spawning and prohibiting
  invoking `delegate-cli`, `delegate-chain`, `codex`, `agy`, `claude`, or `opencode`. Note that `SUPERPOWERS_HYBRID_DEPTH`
  in `delegate-cli` is an accidental-delegation guard, not a security boundary.

## 5. Ledger Compatibility and Resumption

- Keep `<workspace>/progress.md` in **100% canonical Superpowers format**
  (Line 1 `# SDD ledger — plan: <plan-path>`, completed tasks as
  `Task <N>: complete (...)`, and **never** write `fix round` lines).
- Store hybrid-only session state (approved routing table, fallback chains and
  `on_quota`, `review_frequency`,
  implementation handoff, background dispatches, pending Gate 2 findings and any
  Gate 3 pause) in
  `<workspace>/hybrid-session.md` inside the Superpowers workspace.
- On resumption, read `<workspace>/progress.md` for completed tasks and
  `<workspace>/hybrid-session.md` for routing, any handoff, background dispatches,
  pending triage, and Gate 3 pauses before choosing the next action.
