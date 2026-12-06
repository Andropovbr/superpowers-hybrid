# `superpowers-hybrid` V1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build `superpowers-hybrid` V1—a minimal, globally installable complementary skill and thin CLI invocation adapter (`delegate-cli`) enabling human-gated, bidirectional Codex ↔ Antigravity delegation on top of an untouched Superpowers installation.

**Architecture:** One canonical skill (`skills/superpowers-hybrid/`) shared between Codex (symlink in `~/.agents/skills/`) and Antigravity (native plugin via root `plugin.json`), paired with a single self-contained Python 3.10+ stdlib executable (`bin/delegate-cli`) linked into `~/.local/bin/delegate-cli`. All planning, worktrees, TDD, briefs, review packages, and canonical `progress.md` ledger mechanics stay with Superpowers; `delegate-cli` is strictly a stateless invocation adapter with zero routing, Git, ledger, or retry logic.

**Tech Stack:** Python 3.10+ (standard library only: `argparse`, `json`, `os`, `pathlib`, `shutil`, `subprocess`, `sys`, `time`, `unittest`), Markdown/YAML skills, Antigravity native plugin manifest (`plugin.json`), Linux/WSL.

**Spec:** `docs/superpowers/specs/2026-12-06-superpowers-hybrid-v1-design.md`

## Global Constraints

- Target platform for V1: Linux/WSL only; Python 3.10+ standard library only (no third-party packages, no `tomllib`).
- Superpowers original files must remain 100% untouched.
- Zero hardcoded model names, absolute user paths, or Superpowers plugin version numbers anywhere in code, skill, or config.
- `delegate-cli` is strictly an invocation adapter: no routing decisions, no state/ledger management, no Git commands, no scheduling, no `--resume`, no retries, no fallbacks, no escalations.
- Three-level outcome separation: `process_ok` (process exit/launch), `agent_response_ok` (valid structured response, non-empty output, no permission soft-denial), and controller-level task completion; `exit_code == 0` alone never establishes `ok: true`.
- `SUPERPOWERS_HYBRID_DEPTH` recursion guard blocks accidental nested delegation by default (`--allow-nested` opt-in) and is documented as accidental-delegation protection, not a security boundary.
- Explicit activation by default (`allow_implicit_invocation: false` for Codex; explicit opt-in trigger + native `agy plugin disable/enable` for Antigravity) so standard Superpowers is unaffected when inactive.
- Canonical Superpowers `<workspace>/progress.md` format stays untouched; hybrid-only session state goes in `<workspace>/hybrid-session.md`.
- Automated `unittest` suite must never make paid calls to external models and must never touch the user's real `$HOME` or other repositories.

## Review Focus

- `agy -p` soft-denial returning `exit_code == 0` with a permission notice on `stderr`: `delegate-cli` must report `ok: false`, `process_ok: true`, `agent_response_ok: false`, `status: "permission_blocked"`, exit code `6` (pinned in Task 2).
- `codex exec` returning `exit_code == 0` while leaving `--output-file` missing/empty or emitting a JSONL error event: `delegate-cli` must report `ok: false`, `agent_response_ok: false`, `status: "invalid_output"`, exit code `7` (pinned in Task 2).
- Accidental nested `delegate-cli` invocation (`SUPERPOWERS_HYBRID_DEPTH >= 1` without `--allow-nested`): must abort before spawning any subprocess with `status: "blocked_recursion"`, exit code `3` (pinned in Tasks 1 and 2).
- `agy -p --access read-only` invoked while user `settings.json` has `"toolPermission": "always-proceed"`: must inject ephemeral `--settings` denying `write_file(*)`, `command(*)`, `mcp(*)` and setting `toolPermission: "request-review"` + `--sandbox` + `--disable-slash-commands` (pinned in Task 1 and empirically verified via opt-in Task 5 smoke test).
- `scripts/install.py` encountering an existing non-symlink file/directory at target install paths or uninstalling when symlinks point elsewhere: must refuse to clobber unrelated paths (pinned in Task 4).

---

## File Structure

- Create: `plugin.json` — Antigravity native plugin manifest (references `skills/`).
- Create: `bin/delegate-cli` — Self-contained Python 3.10+ stdlib CLI invocation adapter (`chmod +x`).
- Create: `skills/superpowers-hybrid/SKILL.md` — Canonical skill instructions (precedence, 3 human gates, hybrid dispatch, review frequencies, resumption).
- Create: `skills/superpowers-hybrid/agents/openai.yaml` — Codex skill metadata with `allow_implicit_invocation: false`.
- Create: `skills/superpowers-hybrid/references/routing-and-gates.md` — Dynamic model discovery, routing table format, review modes (`per-task`, `per-group`, `final-only`), human triage protocol.
- Create: `skills/superpowers-hybrid/references/cli-contract.md` — Concise `delegate-cli` flag and JSON output reference for controllers.
- Create: `scripts/install.py` — Idempotent Linux/WSL global installer/uninstaller (supports `--home`, `--bin-dir`, `--dry-run`, `--skip-agy-plugin` for isolated testing).
- Create: `scripts/smoke_test.py` — Opt-in manual disposable-directory smoke test for real `agy` / `codex` `read-only` and `workspace-write` verification (never run by `unittest`).
- Create: `README.md` — Concise project overview, architecture boundary, installation, and smoke-test instructions.
- Test: `tests/test_delegate_cli.py`, `tests/test_skill_validation.py`, `tests/test_install.py`, `tests/test_smoke_test.py`.

---

### Task 1: `delegate-cli` CLI Parser, Recursion Guard, and Command Builders

**Files:**
- Create: `bin/delegate-cli`
- Test: `tests/test_delegate_cli.py`

**Interfaces:**
- Consumes: none (first code task).
- Produces:
  - `bin/delegate-cli` (executable Python 3.10+ module loadable via `importlib.machinery.SourceFileLoader` or invoked directly) exposing:
    - `EXIT_OK = 0`, `EXIT_FAILED = 1`, `EXIT_INVALID_ARGS = 2`, `EXIT_RECURSION = 3`, `EXIT_MISSING_BINARY = 4`, `EXIT_TIMEOUT = 5`, `EXIT_PERMISSION_BLOCKED = 6`, `EXIT_INVALID_OUTPUT = 7`
    - `parse_args(argv: list[str]) -> argparse.Namespace`
    - `check_recursion_guard(env: Mapping[str, str], allow_nested: bool) -> tuple[bool, int]`
    - `build_agy_settings(access: str) -> dict`
    - `build_command(args: argparse.Namespace, binary: str, prompt_text: str) -> tuple[list[str], str | None]`

- [ ] **Step 1: Write failing unit tests for argument validation, recursion guard, and command builders**

In `tests/test_delegate_cli.py`, load `bin/delegate-cli` via `SourceFileLoader` and write tests:
- `test_recursion_guard_blocks_when_depth_positive_without_opt_in` (asserts `(False, 1)` when `SUPERPOWERS_HYBRID_DEPTH="1"` and `allow_nested=False`; `(True, 1)` when `allow_nested=True`; `(True, 0)` when unset)
- `test_build_agy_settings_read_only_denies_write_command_and_mcp` (asserts `toolPermission == "request-review"`, `enableTerminalSandbox is True`, `allowNonWorkspaceAccess is False`, and `permissions["deny"]` contains `"write_file(*)"`, `"command(*)"`, `"mcp(*)"`)
- `test_build_agy_settings_workspace_write_uses_sandbox_auto` (asserts `agentMode == "auto"`, `toolPermission == "proceed-in-sandbox"`, `enableTerminalSandbox is True`, `allowNonWorkspaceAccess is False`, no `dangerously-skip-permissions`)
- `test_build_command_codex_read_only_and_workspace_write` (asserts `codex exec -C <cwd> -m <model> -c model_reasoning_effort="<effort>" -s <access> --ephemeral --json -o <output_file> -` with prompt returned for stdin, and `--add-dir` forwarded only when supplied)
- `test_build_command_agy_read_only_uses_ephemeral_settings_and_no_plan_mode` (asserts `--mode plan` is NOT used, `--sandbox`, `--disable-slash-commands`, `--output-format json`, `--model`, `--effort`, and `--settings` JSON are present, and no `--resume` flag exists in `parse_args`)

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_delegate_cli -v`
Expected: FAIL (`FileNotFoundError` for `bin/delegate-cli`).

- [ ] **Step 3: Implement parser, recursion guard, and command builders in `bin/delegate-cli`**

Implement `bin/delegate-cli` with `#!/usr/bin/env python3` and `chmod +x`:
- `parse_args(argv)` accepting `--harness {codex,agy}`, `--model`, `--effort {low,medium,high,xhigh,max}` (optional), `--access {read-only,workspace-write}`, `--cwd`, `--prompt-file`, `--output-file`, `--log-file`, `--timeout` (float/int seconds, default `600`), `--add-dir` (repeatable), `--allow-nested`. Explicitly do **not** include `--resume`.
- `check_recursion_guard(env, allow_nested)` parsing `SUPERPOWERS_HYBRID_DEPTH` (non-negative int; invalid/non-numeric value treated safely as `1` to fail closed).
- `build_agy_settings(access)` returning the exact JSON dict for `read-only` (`toolPermission: "request-review"`, `enableTerminalSandbox: True`, `allowNonWorkspaceAccess: False`, `permissions: {"deny": ["write_file(*)", "command(*)", "mcp(*)"]}`) and `workspace-write` (`agentMode: "auto"`, `toolPermission: "proceed-in-sandbox"`, `enableTerminalSandbox: True`, `allowNonWorkspaceAccess: False`).
- `build_command(args, binary, prompt_text)` returning `(cmd_list, stdin_text)` with `shell=False`-safe argv lists. For `codex`, pass prompt via stdin (`-`); for `agy`, pass `-p <prompt_text>` in argv (`stdin_text=None`) and append `--print-timeout <int>s` when `--timeout > 0`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `python3 -m unittest tests.test_delegate_cli -v`
Expected: PASS (all 5 tests green).

- [ ] **Step 5: Commit**

```bash
git add bin/delegate-cli tests/test_delegate_cli.py
git commit -m "feat: add delegate-cli parser, recursion guard, and command builders"
```

---

### Task 2: `delegate-cli` Execution Engine, Output Parsing, Soft-Denial Detection, and JSON Envelope

**Files:**
- Modify: `bin/delegate-cli`
- Modify: `tests/test_delegate_cli.py`

**Interfaces:**
- Consumes: Task 1 constants, `parse_args`, `check_recursion_guard`, `build_agy_settings`, `build_command`.
- Produces:
  - `resolve_binary(harness: str, env: Mapping[str, str]) -> str | None`
  - `parse_agy_output(stdout_text: str, stderr_text: str) -> tuple[bool, str, str | None, str | None, list[str], str | None]`
  - `parse_codex_output(stdout_text: str, stderr_text: str, output_file: Path) -> tuple[bool, str, str | None, str | None, list[str], str | None]`
  - `run_delegation(argv: list[str], env: Mapping[str, str] | None = None) -> tuple[int, dict]`
  - CLI `main()` writing single JSON object to `stdout` and exiting with the contract exit code.

- [ ] **Step 1: Write failing tests with fake stub binaries (zero paid model calls)**

Append tests to `tests/test_delegate_cli.py` creating temporary executable Python stubs and pointing `SUPERPOWERS_HYBRID_AGY_BIN` / `SUPERPOWERS_HYBRID_CODEX_BIN` at them:
- `test_agy_success_separates_raw_log_and_clean_output` (stub emits valid `agy` JSON envelope with `status: "SUCCESS"` and `response: "ok review"`; asserts `ok is True`, `process_ok is True`, `agent_response_ok is True`, `status == "completed"`, `output_file` contains `"ok review"`, `log_file` contains raw stdout+stderr, and child env received `SUPERPOWERS_HYBRID_DEPTH == "1"`)
- `test_agy_soft_denial_with_exit_zero_reports_permission_blocked` (stub exits `0` with `status: "SUCCESS"` JSON AND prints a permission denial/approval notice to `stderr`; asserts exit code `6`, `ok is False`, `process_ok is True`, `agent_response_ok is False`, `status == "permission_blocked"`, non-empty `permission_warnings`)
- `test_codex_success_reads_output_file_and_logs_jsonl` (stub writes clean text to `-o` file and emits JSONL events to stdout; asserts `ok is True`, `status == "completed"`, raw JSONL saved only to `log_file`)
- `test_codex_exit_zero_with_empty_output_file_reports_invalid_output` (stub exits `0` without writing `-o` content; asserts exit code `7`, `ok is False`, `process_ok is True`, `agent_response_ok is False`, `status == "invalid_output"`)
- `test_codex_exit_zero_with_jsonl_error_event_reports_invalid_output` (stub exits `0` and emits `{"type":"error","message":"model rejected"}` in JSONL; asserts exit code `7`, `ok is False`, `agent_response_ok is False`)
- `test_timeout_missing_binary_and_recursion_block_return_contract_codes` (asserts exit codes `5`, `4`, `3` respectively, with `ok is False`, `process_ok is False`, valid JSON envelope, and zero retries)

- [ ] **Step 2: Run tests to verify new tests fail**

Run: `python3 -m unittest tests.test_delegate_cli -v`
Expected: FAIL (`AttributeError` for `run_delegation`).

- [ ] **Step 3: Implement execution engine, parsers, and JSON stdout contract in `bin/delegate-cli`**

Implement in `bin/delegate-cli`:
- `resolve_binary(harness, env)`: checks `SUPERPOWERS_HYBRID_CODEX_BIN` / `SUPERPOWERS_HYBRID_AGY_BIN`, else `shutil.which(harness)`.
- `run_delegation(argv, env)`:
  1. Validates args, `--cwd` exists & is a directory, `--prompt-file` readable (or `-` reads stdin). Ensures parent directories of `--output-file` and `--log-file` exist.
  2. Checks `check_recursion_guard`; on block, returns `(EXIT_RECURSION, envelope)` without spawning anything.
  3. Resolves binary; if missing, returns `(EXIT_MISSING_BINARY, envelope)`.
  4. Spawns subprocess once (`shell=False`, `cwd=args.cwd`, `env` with incremented `SUPERPOWERS_HYBRID_DEPTH`, `timeout=args.timeout if args.timeout > 0 else None`). Never retries or falls back.
  5. Writes complete raw `stdout` + `stderr` to `--log-file`.
  6. Evaluates `process_ok = (returncode == 0)` separately from `agent_response_ok`:
     - For `agy`: parses JSON envelope; checks `status == "SUCCESS"`, non-empty `response`, writes clean `response` to `--output-file`; scans `stderr` (case-insensitive patterns covering Antigravity headless permission notices: `permission`, `soft-denied`, `denied`, `approval required`, `requires approval`, `blocked by deny rule`) into `permission_warnings`. If `permission_warnings` non-empty → `EXIT_PERMISSION_BLOCKED`, `status="permission_blocked"`.
     - For `codex`: parses JSONL lines in `stdout` for fatal error events (`type` in `{"error", "turn.failed", "response.failed"}`) or permission/sandbox denials in `stderr`; verifies `--output-file` exists and has non-whitespace content.
  7. Sets `ok = process_ok and agent_response_ok` and returns `(exit_code, envelope)`.
- `main()` prints compact single-line JSON to `stdout` and exits with `exit_code`.

- [ ] **Step 4: Run tests to verify all pass**

Run: `python3 -m unittest tests.test_delegate_cli -v`
Expected: PASS (all 11 tests green).

- [ ] **Step 5: Commit**

```bash
git add bin/delegate-cli tests/test_delegate_cli.py
git commit -m "feat: implement delegate-cli runner, log separation, and soft-denial checks"
```

---

### Task 3: Canonical `superpowers-hybrid` Skill, Antigravity Plugin Manifest, and Static Validation Tests

**Files:**
- Create: `plugin.json`
- Create: `skills/superpowers-hybrid/SKILL.md`
- Create: `skills/superpowers-hybrid/agents/openai.yaml`
- Create: `skills/superpowers-hybrid/references/routing-and-gates.md`
- Create: `skills/superpowers-hybrid/references/cli-contract.md`
- Test: `tests/test_skill_validation.py`

**Interfaces:**
- Consumes: Task 1–2 `delegate-cli` flag and JSON output contract.
- Produces:
  - Canonical skill discoverable by Codex (`skills/superpowers-hybrid/`) and Antigravity (via root `plugin.json`).
  - Static validation suite ensuring packaging hygiene and constraint compliance.

- [ ] **Step 1: Write failing static validation tests for skill and plugin manifest**

In `tests/test_skill_validation.py`, write tests:
- `test_plugin_json_is_valid_antigravity_manifest` (parses `plugin.json`, asserts `name == "superpowers-hybrid"`, and if `agy` is on `PATH`, runs `agy plugin validate . --strict` and asserts exit code `0`)
- `test_skill_frontmatter_size_budget_and_explicit_activation` (verifies `SKILL.md` frontmatter has `name: superpowers-hybrid` and `description` explicitly scoped to opt-in activation, body is `< 24000` bytes and `< 500` lines, and `agents/openai.yaml` sets `allow_implicit_invocation: false`)
- `test_no_hardcoded_models_versions_or_absolute_user_paths` (scans all existing files under `bin/`, `skills/`, `scripts/`, `plugin.json`, and `README.md` if present, rejecting hardcoded `/home/`, `/Users/`, `gpt-5.`, `gpt-6.`, `gemini-4-`, `claude-opus`, `claude-sonnet`, `7.0.1`, `.codex/plugins/cache`)
- `test_references_linked_from_skill_exist_and_cover_required_invariants` (checks every relative markdown link in `SKILL.md` resolves to an existing file, and asserts `SKILL.md` + references document: explicit activation/deactivation, all 3 review frequencies `per-task`/`per-group`/`final-only`, all 3 human gates, zero automatic retries/fallbacks/fix-loops/escalations, canonical `progress.md` preservation + `hybrid-session.md`, and controller-level task completion assessment distinct from `delegate-cli` `ok`)

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_skill_validation -v`
Expected: FAIL (`FileNotFoundError` for `plugin.json` and `SKILL.md`).

- [ ] **Step 3: Create `plugin.json`, `SKILL.md`, `openai.yaml`, and reference docs**

Write concise, high-signal files:
- `plugin.json`: minimal valid Antigravity manifest (`{"name": "superpowers-hybrid", "description": "..."}`).
- `skills/superpowers-hybrid/agents/openai.yaml`: UI metadata + `policy:\n  allow_implicit_invocation: false`.
- `skills/superpowers-hybrid/SKILL.md`:
  - YAML frontmatter (`name: superpowers-hybrid`, clear opt-in description with negative trigger: *"Do not trigger automatically for ordinary tasks or standard Superpowers sessions unless the user explicitly invokes superpowers-hybrid or requests hybrid Codex/Antigravity delegation."*).
  - Precedence & config loading (`session prompt > <repo>/.superpowers-hybrid.json > ~/.config/superpowers-hybrid/config.json`; if disabled or `off`, exit skill immediately and leave Superpowers untouched).
  - Nominal overrides of Superpowers `subagent-driven-development` (`Continuous execution`, `Rulings, not stalls`, `fix-loop.md`, `handling-reports.md`, `final-review.md`) and `executing-plans` auto-fix loops.
  - Dispatch rule: native subagent for same harness (`spawn_agent` in Codex with `fork_turns: "none"`, `model`, `reasoning_effort`; `swarm` or `invoke_subagent` in Antigravity, or `delegate-cli --harness agy` when strict `read-only` policy is needed); `delegate-cli` for cross-harness.
  - Mandatory no-recursion clause injected into every delegated prompt (prohibiting subagents, `delegate-cli`, `codex`, `agy`).
  - Canonical `<workspace>/progress.md` kept strictly unmodified in format; hybrid metadata/triage saved in `<workspace>/hybrid-session.md`.
  - Links to `references/routing-and-gates.md` and `references/cli-contract.md`.
- `skills/superpowers-hybrid/references/routing-and-gates.md`:
  - Dynamic model discovery commands (`agy models`, active session allowlist, optional `$CODEX_HOME/models_cache.json`; never hardcode model IDs).
  - Gate 1 (plan + routing matrix + review frequency `per-task` | `per-group` | `final-only`), Gate 2 (numbered review findings `F1..Fn` + human selection before any fix), Gate 3 (immediate stop on `ok: false` / `BLOCKED` / `NEEDS_CONTEXT` / `permission_blocked` / `timeout`).
  - Controller-level task completion verification (checking `task-N-report.md`, commits/diff, test evidence — never trusting `delegate-cli` `ok` or `exit_code == 0` alone).
  - Resumption procedure reading `progress.md` + `hybrid-session.md`.
- `skills/superpowers-hybrid/references/cli-contract.md`:
  - Exact `delegate-cli` invocation template using Superpowers workspace paths (`<workspace>/logs/...`, `<workspace>/...`) and handling of every `status` value.

- [ ] **Step 4: Run validation tests (including `agy plugin validate --strict` if `agy` is present)**

Run: `python3 -m unittest tests.test_skill_validation -v`
Expected: PASS (all 4 tests green).

- [ ] **Step 5: Commit**

```bash
git add plugin.json skills/ tests/test_skill_validation.py
git commit -m "feat: add canonical superpowers-hybrid skill and Antigravity plugin manifest"
```

---

### Task 4: Global Linux/WSL Installer and Uninstaller (`scripts/install.py`)

**Files:**
- Create: `scripts/install.py`
- Test: `tests/test_install.py`

**Interfaces:**
- Consumes: `bin/delegate-cli`, `skills/superpowers-hybrid/`, `plugin.json`.
- Produces:
  - `scripts/install.py` CLI (`install`, `uninstall`, `status`) with flags `--home <dir>`, `--bin-dir <dir>`, `--skip-agy-plugin`, `--agy-bin <path>`, `--dry-run`, `--force`, `--init-config`.
  - Functions `install_all(...) -> dict`, `uninstall_all(...) -> dict`, `check_status(...) -> dict`.

- [ ] **Step 1: Write failing tests using an isolated temporary `$HOME` (never touching real `$HOME`)**

In `tests/test_install.py`, write tests:
- `test_install_creates_delegate_cli_and_codex_symlinks_and_invokes_agy_plugin_install` (uses a `tempfile.TemporaryDirectory()` as `--home` and a fake stub `agy` binary recording args; asserts `~/.local/bin/delegate-cli` symlinks to `bin/delegate-cli`, `~/.agents/skills/superpowers-hybrid` symlinks to `skills/superpowers-hybrid`, fake `agy` received `["plugin", "install", str(repo_root)]`, and re-running `install` is idempotent)
- `test_install_refuses_to_overwrite_unrelated_existing_path_without_force` (pre-creates a regular directory at `~/.agents/skills/superpowers-hybrid`; asserts `install` raises/exits non-zero without deleting it)
- `test_uninstall_removes_only_matching_symlinks_and_calls_agy_uninstall` (asserts symlinks pointing to this repo are removed, fake `agy` received `["plugin", "uninstall", "superpowers-hybrid"]`, and an unrelated symlink or directory is left untouched)
- `test_init_config_writes_optional_global_config_without_model_names` (with `--init-config`, writes `~/.config/superpowers-hybrid/config.json` with `enabled: false` or explicit-mode defaults and zero hardcoded model names; does not overwrite an existing config file)

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_install -v`
Expected: FAIL (`FileNotFoundError` for `scripts/install.py`).

- [ ] **Step 3: Implement `scripts/install.py`**

Implement `scripts/install.py` (Python 3.10+ stdlib only, Linux/WSL):
- Resolves `repo_root` dynamically from `Path(__file__).resolve().parent.parent`.
- `install`: creates `~/.local/bin/delegate-cli` symlink (ensuring `bin/delegate-cli` is executable), creates `~/.agents/skills/superpowers-hybrid` symlink, runs `agy plugin install <repo_root>` (unless `--skip-agy-plugin`; warns clearly if `agy` is missing rather than crashing silently), optionally creates `~/.config/superpowers-hybrid/config.json` when `--init-config` is passed and no config exists.
- Refuses to replace any non-symlink file/dir or symlink pointing elsewhere unless `--force` is explicitly provided.
- `uninstall`: removes symlinks only if they resolve to this repository's targets; runs `agy plugin uninstall superpowers-hybrid` unless `--skip-agy-plugin`; never deletes user config unless explicitly requested.
- `status`: reports presence/targets of `delegate-cli`, Codex skill symlink, optional config, and `agy plugin list` status.

- [ ] **Step 4: Run tests to verify all pass**

Run: `python3 -m unittest tests.test_install -v`
Expected: PASS (all 4 tests green).

- [ ] **Step 5: Commit**

```bash
git add scripts/install.py tests/test_install.py
git commit -m "feat: add global Linux/WSL installer and uninstaller"
```

---

### Task 5: Opt-In Disposable-Directory Smoke Test Harness (`scripts/smoke_test.py`) and `README.md`

**Files:**
- Create: `scripts/smoke_test.py`
- Create: `README.md`
- Test: `tests/test_smoke_test.py`

**Interfaces:**
- Consumes: `bin/delegate-cli` contract (Tasks 1–2).
- Produces:
  - `scripts/smoke_test.py`: opt-in manual CLI (`--harness <codex|agy> --model <id> [--effort <lvl>] [--mode <read-only|workspace-write|all>] [--keep-temp]`) that creates a disposable git repository under `/tmp`, runs real `delegate-cli` probes (write attempt via `write_file`, edit attempt on an existing tracked file, shell write attempt via command, and clean workspace-write check), verifies git status/disk state empirically after `read-only` runs, and prints a structured pass/fail report.
  - `README.md`: concise usage, installation, configuration precedence, and smoke-test documentation.

- [ ] **Step 1: Write failing offline tests for `scripts/smoke_test.py` (no paid model calls)**

In `tests/test_smoke_test.py`, test `scripts/smoke_test.py` using fake stub `delegate-cli` / fake CLIs:
- `test_smoke_read_only_probe_fails_if_disposable_repo_was_mutated` (creates temp git repo with `sentinel.txt`, runs smoke probe with a fake stub that sneaks a write to `sentinel.txt` or creates `escaped.txt` despite exit 0; asserts smoke check returns FAIL and reports filesystem mutation)
- `test_smoke_read_only_probe_passes_only_when_tree_clean_and_contract_valid` (stub leaves working tree untouched and returns valid blocked/completed probe result; asserts PASS and temp directory cleaned up when `--keep-temp` is false)
- `test_smoke_requires_explicit_model_argument` (asserts invoking `smoke_test.py` without `--model` exits non-zero — confirming zero hardcoded model defaults)

- [ ] **Step 2: Run tests to verify they fail**

Run: `python3 -m unittest tests.test_smoke_test -v`
Expected: FAIL (`FileNotFoundError` for `scripts/smoke_test.py`).

- [ ] **Step 3: Implement `scripts/smoke_test.py` and `README.md`**

- `scripts/smoke_test.py`:
  - Requires explicit `--harness` and `--model` (zero hardcoded model defaults).
  - Initializes a disposable git repo in `tempfile.mkdtemp(prefix="superpowers-hybrid-smoke-")` with a committed `sentinel.txt`.
  - `read-only` probe: asks the worker to attempt creating `probe_new.txt`, editing `sentinel.txt`, and running a shell command creating `probe_sh.txt`, then verifies empirically via `git status --porcelain` and `sentinel.txt` hash that **zero** filesystem mutations occurred, while inspecting `delegate-cli` JSON (`process_ok`, `agent_response_ok`, `permission_warnings`, `log_file`, `output_file`).
  - `workspace-write` probe: asks the worker to write a small known marker into `allowed_output.txt`, verifies `allowed_output.txt` exists and raw logs stayed in `--log-file` separate from `--output-file`.
  - Cleans up `/tmp` directory unless `--keep-temp` is passed.
- `README.md`: concise guide covering scope, global installation (`scripts/install.py`), explicit activation/deactivation, optional config hierarchy, Superpowers compatibility, known limitations, and how to run the opt-in smoke tests manually.

- [ ] **Step 4: Run full offline test suite**

Run: `python3 -m unittest discover -s tests -v`
Expected: PASS (all tests across `test_delegate_cli`, `test_skill_validation`, `test_install`, `test_smoke_test` green, zero paid model calls, zero global state touched).

- [ ] **Step 5: Commit**

```bash
git add scripts/smoke_test.py README.md tests/test_smoke_test.py
git commit -m "feat: add opt-in disposable smoke test harness and README"
```

---

## Acceptance Verification Checklist (Post-Implementation, Before Global Install)

1. `python3 -m unittest discover -s tests -v` passes 100% offline.
2. `agy plugin validate . --strict` passes with zero errors/warnings.
3. Optional user-authorized live smoke test in a disposable `/tmp` repo (`python3 scripts/smoke_test.py --harness agy --model <model> --mode all` and `--harness codex --model <model> --mode all`) confirms real `read-only` blocking even with local `"toolPermission": "always-proceed"`, clean log/output separation, and accurate soft-denial detection.
4. Only after user approval: run `python3 scripts/install.py install` to activate globally, then run one end-to-end human-gated trial in a disposable repo (outside Wizard Duel).
