# `superpowers-hybrid` V1 — Design Specification

Date: 2026-12-06
Status: Approved architecture, updated after the V1 code review

## 1. Intent and Why

Superpowers provides a strong software development methodology (brainstorming, planning, git worktrees, TDD, verification, structured review, and resumable ledgers), but dispatches subagents exclusively within the single host harness running the session.

`superpowers-hybrid` is a minimal complementary extension installed globally once on the user's machine. It enables bidirectional multi-harness delegation between **Codex** and **Antigravity (`agy`)** while keeping Superpowers completely untouched, reusing its artifacts/scripts/ledger, and placing explicit human approval gates around implementation, review triage, and failure handling.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals (V1)
- Install globally once and work in any repository on Linux/WSL without per-project setup, script copying, or external runtime dependencies.
- Maintain a **single canonical skill source** shared between Codex (via symlink in `~/.agents/skills/`) and Antigravity (via native plugin installation).
- Provide a **single shared `delegate-cli`** executable on `PATH` (`~/.local/bin/delegate-cli`) for cross-harness and explicitly approved same-harness CLI invocations.
- Activate **explicitly by default** so standard Superpowers behavior is completely unaffected when `superpowers-hybrid` is not invoked or is disabled.
- Support bidirectional control. Prefer native delegation within the controller's harness when its permissions satisfy the requested access. Use the approved `delegate-cli` route for cross-harness calls or when native permissions are insufficient.
- Allow manual selection or dynamic suggestion of `(harness, model, reasoning effort)` per phase/task without hardcoding model names, absolute user paths, or plugin versions.
- Support session-configurable review frequency: `per-task`, `per-group`, or `final-only`.
- Enforce strict human-in-the-loop gates: approval before implementation, human triage/selection of review findings before any fix, and immediate stop on errors/blockers with zero automatic retries, fallbacks, fix-loops, or model escalations.
- Keep global preferences optional (`~/.config/superpowers-hybrid/config.json`) with optional project-level (`<repo>/.superpowers-hybrid.json`) and session-level overrides.

### Non-Goals (V1)
- Windows / macOS support (V1 targets Linux/WSL only).
- `--resume` for external CLI workers (external workers run as independent, artifact-backed invocations using Superpowers briefs/diffs; controller resumption uses the existing Superpowers ledger).
- Marketplace publishing/distribution.
- Custom hooks, schedulers, advanced parallel execution engines, or custom OS sandboxing layers.
- Support for harnesses beyond Codex and Antigravity.
- Incorporating Polyagent as a runtime dependency (its principles—visible routing announcements, explicit no-retry/no-fallback policy, dynamic capability inspection—are adopted by design only).

### Anti-Goals
- Do **not** build a new orchestration runtime or daemon.
- Do **not** fork, patch, or modify the installed Superpowers plugin.
- Do **not** duplicate Superpowers planning, TDD, worktree, brief, diff-packaging, or ledger responsibilities.
- Do **not** hide raw tool/permission failures behind `exit_code == 0`.

## 3. Approaches Considered

| Approach | Summary | Tradeoffs | Decision |
| :--- | :--- | :--- | :--- |
| **A. Pure Markdown skill** | Skill instructs controller to assemble `codex exec` / `agy -p` shell commands directly. | Smallest footprint, zero code; high risk of prompt-escaping bugs, wrong flags (`agy` lacks `-C`, `--mode plan` does not isolate), silent `agy` soft-denials returning exit 0, and raw logs polluting controller context. | Rejected for V1 due to prior headless `agy` friction. |
| **B. Superpowers + Polyagent + Glue** | Install Polyagent for TSV routing/callouts plus a glue layer for Superpowers gates. | Reuses TSV difficulty routing; introduces a second routing governance system that competes with Superpowers tasks/skills and still lacks human gates and Superpowers artifact awareness. | Rejected for V1 to avoid dual-governance complexity. |
| **C. Minimal complementary skill + thin `delegate-cli` adapter (Chosen)** | One canonical skill (`superpowers-hybrid`) handling routing/gates + one stdlib Python invocation adapter (`delegate-cli`) handling CLI flags, permission settings, log/output separation, and structured exit reporting. | Minimal code strictly scoped to CLI invocation mechanics; zero orchestration logic in code; completely preserves untouched Superpowers workflows. | **Approved for V1.** |

## 4. Technical Safeguards and Constraints

1. **Zero modifications to Superpowers:** All Superpowers files remain untouched. Superpowers scripts (`sdd-workspace`, `task-brief`, `review-package`) are invoked via the active Superpowers skill's own paths, never hardcoded with versions or user-specific directories.
2. **No hardcoded models, absolute paths, or plugin versions:**
   - Models are discovered dynamically at runtime (`agy models` / Antigravity `swarm` model list for Antigravity; active session allowlist or best-effort `$CODEX_HOME/models_cache.json` for Codex; user-supplied identifiers accepted without a hardcoded allowlist).
   - Binaries resolve via `PATH` (`delegate-cli`, `codex`, `agy`) with optional env var overrides (`SUPERPOWERS_HYBRID_CODEX_BIN`, `SUPERPOWERS_HYBRID_AGY_BIN`).
   - Python target is **Python 3.10+ standard library only** (no `tomllib` or third-party packages; JSON for config files).
3. **Real sandbox/permission boundaries (never assume `--mode plan` isolates):**
   - `codex exec` sandboxes model-generated commands at the OS level via `-s read-only` and `-s workspace-write`. Confirm any other tool permissions and protected paths separately.
   - `agy -p --mode plan` only prepends planning instructions and does **not** restrict file writes or shell commands (and user `settings.json` may contain `"toolPermission": "always-proceed"`).
   - For `agy` `--access read-only`, `delegate-cli` passes `--sandbox`, `--disable-slash-commands`, and an ephemeral `--settings` JSON setting `toolPermission: "request-review"`, `enableTerminalSandbox: true`, `allowNonWorkspaceAccess: false`, and `permissions.deny: ["write_file(*)", "command(*)", "mcp(*)"]`.
   - Antigravity permission rules operate at the policy layer. **Disposable-directory smoke tests** must verify that `write_file`, `edit_file`, and shell writes are blocked in `read-only` mode even with `always-proceed` in the loaded settings. A probe with missing tool evidence for any of those operations is inconclusive.
4. **Three-level outcome separation (exit code 0 is never sufficient):**
   - **Process success (`process_ok`):** binary launched, did not time out, not blocked by recursion guard, exited `0`.
   - **Valid agent response (`agent_response_ok`):** structured output parsed cleanly, terminal agent status is `SUCCESS`/completed, non-empty response written to `--output-file`, and zero permission soft-denials detected in `stderr`/events.
   - **Task completion:** the controller checks the task report (`task-N-report.md`), status, actual worktree diff, and test evidence. The controller then owns the Git writes and applies the approved review frequency before updating the canonical ledger.
5. **Ledger compatibility (verified against Superpowers `task-done` and `resuming.md`):**
   - Superpowers `progress.md` relies on Line 1 being `# SDD ledger — plan: <plan-path>`, completed tasks matching `Task <N>: complete (...)`, and avoiding dangling `fix round` lines.
   - `superpowers-hybrid` keeps `<workspace>/progress.md` in **100% pure canonical Superpowers format**.
   - Hybrid-only session metadata (approved routing matrix, `review_frequency`, review boundaries, implementation handoff, pending triage, and Gate 3 pauses) is stored in `<workspace>/hybrid-session.md` inside the same Superpowers plan workspace (`.superpowers/sdd/<slug>/`).
   - Turning `superpowers-hybrid` off mid-plan leaves `progress.md` completely valid for plain Superpowers resumption.
6. **Accidental recursion guard (not a security boundary):**
   - Delegated prompts include the explicit no-subagent / no-nested-delegation clause.
   - `delegate-cli` additionally checks `SUPERPOWERS_HYBRID_DEPTH` (refusing execution when `>= 1` unless `--allow-nested` is explicitly passed) and increments it for the child process. This prevents accidental loops; it is explicitly documented as an accidental-delegation guard, not a security boundary.
7. **Zero automatic recovery loops:**
   - Neither `delegate-cli` nor the skill performs automatic retries, fallback routing, automatic fix-loops, or automatic model escalations.

## 5. Architecture and Component Design

### 5.1 Repository Layout (`superpowers-hybrid`)

```text
superpowers-hybrid/
├── .gitignore
├── README.md
├── plugin.json                              # Antigravity native plugin manifest
├── bin/
│   └── delegate-cli                         # Single shared Python 3.10+ stdlib CLI adapter
├── skills/
│   └── superpowers-hybrid/
│       ├── SKILL.md                         # Canonical skill (shared by Codex and Antigravity)
│       ├── agents/
│       │   └── openai.yaml                  # Codex metadata with allow_implicit_invocation: false
│       └── references/
│           ├── routing-and-gates.md         # Dynamic model discovery, routing table, 3 gates, review modes
│           └── cli-contract.md              # delegate-cli flags, JSON output, failure handling
├── scripts/
│   ├── install.py                           # Global Linux/WSL installer/uninstaller (idempotent)
│   └── smoke_test.py                        # Opt-in manual disposable-dir smoke test (never run by unittest)
├── tests/
│   ├── test_delegate_cli.py                 # Unit + fake-CLI subprocess tests (zero paid calls)
│   ├── test_skill_validation.py             # Frontmatter, size budget, no hardcoded models/paths/versions
│   ├── test_install.py                      # Isolated temp-$HOME install/uninstall tests
│   └── test_smoke_test.py                   # Offline validation of smoke_test harness logic
└── docs/
    └── superpowers/
        ├── specs/
        │   └── 2026-12-06-superpowers-hybrid-v1-design.md
        └── plans/
            └── 2026-12-06-superpowers-hybrid-v1.md
```

### 5.2 Global Installation and Sharing (Linux/WSL)

One-time installation via `python3 scripts/install.py install` (and clean removal via `uninstall`):
- **Shared CLI:** `~/.local/bin/delegate-cli` -> symlink to `<repo>/bin/delegate-cli`.
- **Codex skill:** `~/.agents/skills/superpowers-hybrid` -> symlink to `<repo>/skills/superpowers-hybrid`.
  - `agents/openai.yaml` sets `policy.allow_implicit_invocation: false` so Codex loads it only when explicitly invoked (`$superpowers-hybrid` or direct request), preserving normal Superpowers operation by default.
- **Antigravity plugin:** installed via `agy plugin install <repo>` (which uses root `plugin.json` pointing to `skills/superpowers-hybrid`).
  - `SKILL.md` description states explicit opt-in activation (`Use ONLY when the user explicitly activates superpowers-hybrid or hybrid multi-harness delegation...`) and Antigravity natively supports `agy plugin disable/enable superpowers-hybrid`.
- **Optional config files (never required per project):**
  1. Session prompt directives (highest precedence: `superpowers-hybrid on|off`, routing, review frequency)
  2. `<repo-root>/.superpowers-hybrid.json` (optional project override)
  3. `~/.config/superpowers-hybrid/config.json` (optional global defaults; schema: `enabled`, `review_frequency`, `default_timeout_seconds`, optional user-defined `phase_preferences`)

When an explicit `--home` is used, local targets and the Antigravity child use
that home. The installer checks both link destinations for conflicts before
changing either.

### 5.3 `delegate-cli` Contract (V1 — No `--resume`)

Strictly an invocation adapter: zero routing decisions, zero state/ledger handling, zero Git commands, zero scheduling, zero retries.

**CLI interface:**
```text
delegate-cli \
  --harness <codex|agy> \
  --model <model-id> \
  [--effort <low|medium|high|xhigh|max>] \
  --access <read-only|workspace-write> \
  --cwd <existing-directory> \
  --prompt-file <path-or-dash-for-stdin> \
  --output-file <path> \
  --log-file <path> \
  [--timeout <seconds>] \
  [--add-dir <dir>]... \
  [--allow-nested]
```

**Execution rules:**
- Resolve relative adapter paths from the caller's directory and reject prompt,
  output, and log aliases before writing. Accept `--add-dir` only with
  `workspace-write`. Timeouts are finite and nonnegative, with zero disabling the
  deadline. Cleanup signals the original subprocess group and bounds the wait for its output.
- `codex`:
  - `read-only`: `codex exec -C <cwd> -m <model> [-c model_reasoning_effort="<effort>"] -s read-only --ephemeral --json -o <output-file> -`
  - `workspace-write`: `codex exec -C <cwd> -m <model> [-c model_reasoning_effort="<effort>"] -s workspace-write [--add-dir <dir>...] --ephemeral --json -o <output-file> -`
  - Raw stdout+stderr JSONL events go strictly to `--log-file`. Final agent message is written by `-o` (verified non-empty and corroborated against JSONL terminal/error events).
- `agy`:
  - Executed with subprocess `cwd=<cwd>` and `shell=False`.
  - `read-only`: `agy -p <prompt-text> --model <model> [--effort <effort>] --output-format json --sandbox --disable-slash-commands --settings '<read-only-settings-json>'` (prompt read from `--prompt-file` and passed directly as an argv element with `shell=False`, avoiding any shell quoting issues).
  - `workspace-write`: `agy -p <prompt-text> --model <model> [--effort <effort>] --output-format json --sandbox --disable-slash-commands --settings '<workspace-write-settings-json>' [--add-dir <dir>...]`.
  - Raw stdout JSON envelope + stderr diagnostics are written to `--log-file`; parsed `.response` is written cleanly to `--output-file`.
  - Soft-denial detection: scans `stderr` (and JSON error/status fields) for permission denial/ask notices; if detected, sets `agent_response_ok: false`, `ok: false`, `status: "permission_blocked"` even when `exit_code == 0`.

**Stdout JSON output contract (single JSON object):**
```json
{
  "ok": true,
  "status": "completed",
  "process_ok": true,
  "agent_response_ok": true,
  "harness": "agy",
  "requested_model": "...",
  "requested_effort": "...",
  "observed_model": null,
  "access": "read-only",
  "cwd": "...",
  "exit_code": 0,
  "duration_seconds": 4.2,
  "permission_warnings": [],
  "output_file": "...",
  "log_file": "...",
  "error": null
}
```
- `status` enum: `completed`, `failed`, `timeout`, `permission_blocked`, `blocked_recursion`, `invalid_output`, `invalid_args`, `missing_binary`.
- `ok` is `true` **if and only if** `process_ok == true` AND `agent_response_ok == true`.
- Exit code of `delegate-cli` itself: `0` when `ok` is `true`; non-zero otherwise (`2` invalid args, `3` recursion blocked, `4` missing binary, `5` timeout, `6` permission blocked, `7` invalid/empty agent response, `1` subprocess failure).

### 5.4 Integration, Precedence, and Execution Flow

1. **Precedence:** Session prompt > `.superpowers-hybrid.json` > `~/.config/superpowers-hybrid/config.json` > Superpowers skill defaults. Relies on `using-superpowers` explicit rule that user/session instructions take precedence over skills.
2. **Dispatch selection:**
   - Target harness == current harness: prefer native delegation when its verified permissions satisfy the requested access.
     - In Codex: native `spawn_agent` (`fork_turns: "none"`, explicit `model` and `reasoning_effort`).
     - In Antigravity: native `swarm` (`action: "add"`, exact model) when exact model selection is needed, or `invoke_subagent` only when the generic tier matches.
     - If native permissions are insufficient or unverifiable, propose `delegate-cli` for the same harness before dispatch. If no route meets the access requirement, wait for a human decision. State only the isolation verified for the chosen route.
   - Target harness != current harness: `delegate-cli` with paths to Superpowers artifacts (`task-N-brief.md`, `task-N-report.md`, `review-*.diff`), storing raw logs in `<workspace>/logs/` inside `.superpowers/sdd/<slug>/`.
3. **Human gates (nominal overrides of Superpowers `Continuous execution`, `fix-loop.md`, `handling-reports.md`, `final-review.md`):**
   - **Gate 1 (Pre-implementation):** After `writing-plans`, present the plan, proposed routing table with access and transport, and `review_frequency` (`per-task` | `per-group` | `final-only`). Wait for explicit approval. The approved frequency supersedes the original per-task and final review schedule. For deferred reviews, record verified tasks in the canonical ledger and review boundaries in the hybrid file.
   - **Gate 2 (Post-review triage):** Generate `review-package` for the configured range (task, group, or `MERGE_BASE..HEAD`), dispatch independent `read-only` reviewer, save pending findings to `<workspace>/hybrid-session.md`, present numbered findings (`F1`, `F2`, ...), and wait for human selection of which items to fix and with which `(harness, model, effort)`. Never auto-fix or auto-re-review.
   - **Gate 3 (Error / blocker):** On `ok: false`, `BLOCKED`, `NEEDS_CONTEXT`, `permission_blocked`, or `timeout`, save the blocked scope and diagnostics in `<workspace>/hybrid-session.md` and wait for explicit authorization to proceed.
4. **Implementation and Git handoff:** The controller establishes the worktree and records `BASE` (or `FIX_BASE` for approved fixes) before dispatch. Native and external implementers edit, test, and report changed files and test results. In the delegated prompt, this handoff replaces any plan or template instruction to stage changes, commit, or report commit SHAs. The controller verifies the report, worktree diff, and tests, then stages and commits the verified changes. `review-package` consumes the existing committed ranges from Superpowers. Worker permissions and the adapter's Git-free contract stay as specified.
5. **Resumption:** Read the canonical `<workspace>/progress.md` and the hybrid file before choosing the next action. Restore any open Gate 3 pause. Reconcile a pending Git handoff against its saved base, worktree, report, and Git history so a controller commit already present can be reviewed and recorded without repeating implementation. Restore pending triage and due reviews using the approved cadence.

## 6. Known Limitations (V1)

- **Cross-harness sandbox approvals:** Calling `agy` from a sandboxed Codex session (or `codex` from a sandboxed Antigravity session) requires host network and credential directory access (`~/.gemini/antigravity-cli/` or `~/.codex/`), so the host harness will typically prompt for command approval outside its sandbox.
- **Antigravity `read-only` is policy-layer, not OS mount-layer:** `permissions.deny` blocks tool calls (`write_file(*)`, `command(*)`, `mcp(*)`), whereas `codex exec -s read-only` enforces OS-level sandboxing. Must be validated with disposable smoke tests.
- **Visibility of individual denials:** The normal headless output may omit a tool call, target, or denial. A clean worktree and final agent message alone leave the probe inconclusive. The next manual validation can collect the native diagnostics described in the [README](../../../README.md#read-only-diagnostics). The adapter still uses its existing output formats.
- **No external worker `--resume` in V1:** Follow-up fixes on an external harness run as fresh artifact-backed invocations referencing the brief, prior report, and selected findings.
- **Controller requires Superpowers installed:** To use Antigravity as controller, Superpowers must also be installed in Antigravity (`agy plugin install`).
- **Soft enforcement of gates in Markdown:** Gates rely on instruction precedence and persistence in `hybrid-session.md` rather than hard hooks (by design for V1 simplicity).
- **Timeout boundary:** Cleanup covers processes in the original subprocess group. A descendant that moves to a different group or session can survive.

## 7. Left to Builder (Explicit Calls Settled Here)

- **Prompt delivery to `agy -p`:** V1 passes the prompt as one argv element with `shell=False`. Use short prompts referencing existing artifacts to stay within OS argument limits.
- **`bin/delegate-cli` structure:** Single self-contained executable Python script with importable functions (or `bin/delegate-cli` thin entry point + `src/delegate_cli.py`? Decision: single self-contained file `bin/delegate-cli` + `importlib` loading in tests, or tiny package? **Builder call:** keep `bin/delegate-cli` as a single self-contained Python 3.10+ script with `#!/usr/bin/env python3` so symlinking `~/.local/bin/delegate-cli -> <repo>/bin/delegate-cli` works directly with zero `PYTHONPATH` or packaging setup!).
