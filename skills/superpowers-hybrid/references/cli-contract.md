# `delegate-cli` and `delegate-chain` Contract Reference

`delegate-cli` is a stateless CLI invocation adapter on `PATH`. It performs no
routing, no Git operations, no ledger reads/writes, no scheduling, and no retries.

## Invocation Template

Write the filled Superpowers prompt (implementer, reviewer, or phase brief +
explicit no-subagent/no-recursion clause) to a file under `<workspace>/prompts/`,
then invoke the adapter. Before a plan exists, use the directory from "Steps before the
plan exists" in `routing-and-gates.md` as `<workspace>`.

```bash
delegate-cli \
  --harness <codex|agy|claude|opencode> \
  --model <model-id> \
  --effort <low|medium|high|xhigh|max> \
  --access <read-only|workspace-write> \
  --cwd <worktree-path> \
  --prompt-file <workspace>/prompts/<step>.md \
  --output-file <workspace>/outputs/<step>.md \
  --log-file <workspace>/logs/<step>.log \
  --timeout 600
```

Notes:
- `--effort` is optional; omit if not specified for the selected model.
- `--add-dir <path>` is repeatable when `workspace-write` needs an extra writable
  directory. The adapter rejects it in `read-only`.
- Use distinct files for the prompt, clean response, and raw log. Relative
  `--cwd`, `--prompt-file`, `--output-file`, and `--log-file` are interpreted
  from the directory invoking the adapter.
- `--timeout` takes a finite number of seconds. Use `0` to omit the time limit.
- The `claude` adapter passes `--setting-sources ""` and
  `--strict-mcp-config`. Carry the project rules in the prompt or brief
  and verify effective startup behavior for the selected route.
- `opencode` takes `--model provider/model`. `--effort` selects the model variant
  `provider/model#<effort>`; a variant the model does not offer fails. A `#variant`
  in `--model` cannot be combined with `--effort`.
- `opencode` workers use a private, temporary profile and disable project
  config and Claude integration. From the user's global config (files,
  `OPENCODE_CONFIG`, `OPENCODE_CONFIG_CONTENT`) only the provider keys (`providers`,
  `provider`, `enabled_providers`, `disabled_providers`) are kept, and the stored
  credentials are copied into the profile. The project's `AGENTS.md` files, from the
  repository root to `--cwd`, are passed as instructions. The generated agent
  excludes skill, MCP, web and subagent tools. Both modes require `bwrap` on `PATH`.
  Global provider settings can select provider packages and stay trusted input.
  An invalid global config or a non-object `OPENCODE_CONFIG_CONTENT` is
  `invalid_args`.
- An `opencode` run is `completed` only when its last step finished with `stop` and
  has text. The answer is that step's text, joined to earlier steps cut at the output
  limit; text from earlier steps that called tools is never the answer.
- `claude` with `workspace-write` needs `bwrap` and `socat` on `PATH`. Without them
  the adapter refuses to launch the worker.
- No `--resume` flag exists in V1: every external call is independent and relies
  on Superpowers artifacts on disk (`task-N-brief.md`, `task-N-report.md`,
  `review-*.diff`).
- `SUPERPOWERS_HYBRID_DEPTH` prevents accidental recursive calls (not a security
  boundary); never pass `--allow-nested` unless the human explicitly authorized it.

## JSON Output Envelope (`stdout`)

`delegate-cli` prints a single JSON object to `stdout` and writes all raw child
`stdout`/`stderr` exclusively to `--log-file`:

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
  "error": null,
  "quota_kind": null,
  "quota_scope": null,
  "reset_at": null,
  "retry_after": null,
  "retry_after_estimated": false
}
```

The quota fields are set only with `quota_exhausted`:

- `quota_kind`: `usage_limit` (a plan window, credit, or spend limit) or `rate_limit`
  (a temporary throttle or overload).
- `quota_scope`: `account`, `provider:<id>` for `opencode` (each provider has its own
  account), or `model:<name>` when the CLI names the limited model or
  family.
- `reset_at` (UTC) and `retry_after` (seconds): the reset reported by the CLI. A time
  without a timezone is read as local time, on the next day if it has passed.
- `retry_after_estimated`: `true` when no reset time could be read. The estimate comes
  from `--quota-cooldown` (default 3600 seconds) for `usage_limit` or
  `--rate-limit-wait` (default 60 seconds) for `rate_limit`.

Detection reads only the failure message or limit event written by the CLI. The `agy`
patterns are **unverified**: they come from strings in its binary, so an `agy` quota
failure can still appear as `failed`.

## Status Handling

| `status` | Exit Code | Controller Action |
| :--- | :---: | :--- |
| `completed` (`ok: true`) | `0` | Read `--output-file`. For implementation, verify the report, worktree diff and tests before the controller stages and commits the changes. |
| `permission_blocked` | `6` | Stop at Gate 3. Report `permission_warnings` and `--log-file`; note that `agy -p` soft-denies tools with exit `0`. |
| `quota_exhausted` | `8` | Stop at Gate 3. Only `delegate-chain` may move to another agent. Report `quota_kind`, `quota_scope`, `reset_at`, and whether the time is estimated. A writing worker may have left partial edits. |
| `invalid_output` | `7` | Stop at Gate 3. Do not treat `process_ok: true` as success; inspect `error` and `--log-file`. |
| `timeout` | `5` | Stop at Gate 3. The adapter sent termination to the original child process group and bounded the wait for its output. |
| `blocked_recursion` | `3` | Stop at Gate 3. Accidental nested delegation was intercepted. |
| `missing_binary` / `invalid_args` / `failed` | `4` / `2` / `1` | Stop at Gate 3 and report exact `error` and `--log-file`. `missing_binary` also covers the sandbox programs required by `claude` with `workspace-write` and by `opencode`, and a harness found only as a Windows executable under WSL (on a drvfs mount such as `/mnt/c`), which cannot use Linux paths and is never launched. |

## `delegate-chain`

`delegate-chain` runs `delegate-cli` along an ordered chain and moves to the next
candidate only on `quota_exhausted`. Any other status ends the run with that result.

```bash
delegate-chain \
  --candidate <harness> <model-id> <effort|default> \
  --candidate <harness> <model-id> <effort|default> \
  --on-quota <ask|auto> \
  --access <read-only|workspace-write> \
  --cwd <worktree-path> \
  --base <BASE-commit> \
  --prompt-file <workspace>/prompts/<step>.md \
  --output-file <workspace>/outputs/<step>.md \
  --log-file <workspace>/logs/<step>.log \
  --timeout 600
```

- `--candidate` repeats in order of preference. `default` omits the effort. Without it,
  `--step <brainstorm|plan|implement|review>` reads the chain from the config.
- `--base` applies to `workspace-write`. It defaults to the current `HEAD`.
- `--timeout` applies to each attempt. Attempt N logs to `<step>.attempt-N.log`.
- `--dry-run` prints the resolved chain, settings, and active cooldowns without
  launching a worker.
- `--add-dir` and `--allow-nested` work as in `delegate-cli`. The prompt must be a file.

On `usage_limit`, it saves a cooldown until the reset and skips that candidate in later
runs. An `opencode` limit covers the candidates of the same provider (`provider:<id>`),
or only the same `provider/model`, in every `#variant`, for `model:` scopes. opencode
IDs are compared literally. On `rate_limit`, it waits, tries the same candidate once more, and then moves on.

| Option | Config key | Default | Meaning |
| :--- | :--- | :---: | :--- |
| `--on-quota` | `on_quota` | `ask` | `ask` stops at the first limit; `auto` continues |
| `--quota-cooldown` | `quota_cooldown_seconds` | `3600` | Cooldown when the reset time is unknown |
| `--rate-limit-wait` | `rate_limit_wait_seconds` | `60` | Wait when the CLI gives no delay |
| `--rate-limit-max-wait` | `rate_limit_max_wait_seconds` | `300` | A longer wait is treated as a cooldown |

Cooldowns are saved in `${XDG_STATE_HOME:-$HOME/.local/state}/superpowers-hybrid/cooldowns.json`
with a salted hash of the account. Pass `--ignore-cooldown` only when the human asks to
try anyway. It also skips the `agy usage` check made before each `agy` dispatch.

The output is the `delegate-cli` envelope of the last candidate, plus:

- `attempts`: every candidate tried or skipped, with its status, quota fields, and log.
  Skipped ones have the status `skipped_cooldown` or `skipped_exhausted`.
- `chain_stop`: why a limited chain ended, otherwise `null`.
  - `ask`: the mode is `ask` and a candidate is limited.
  - `partial_edits`: the attempt changed files or `HEAD`.
  - `tree_not_at_base`: the tree already differed from `BASE`.
  - `unverifiable_tree`: no Git repository, or `--add-dir` was used.
  - `chain_exhausted`: every candidate is limited.
- `next_candidate`: the next one without a saved cooldown, or `null`.
- `changed_paths`: up to 50 paths behind `partial_edits` or `tree_not_at_base`. Ignored
  files count as edits.
- `chain_warnings`: problems such as a cooldown that could not be saved. Report them.
- `on_quota`: the mode that was applied.

Exit codes and statuses are those of `delegate-cli`.

## Sandbox and Isolation Caveat

Before dispatch, check the effective writable roots, Git metadata
placement, authentication and MCP configuration for the selected route.
See the [worker isolation audit](../../../docs/worker-isolation.md) for
the four-harness matrix and verification limits. Keep raw artifacts in
a private directory and run with a restrictive umask.

- `codex` applies OS-level sandboxing to model-generated commands
  (`-s read-only` / `-s workspace-write`). Confirm any other tool permissions
  and protected paths separately before advertising the route's access.
- `agy` `read-only` uses ephemeral `--settings` denying `write_file(*)`,
  `command(*)`, and `mcp(*)` alongside `--sandbox` and `--disable-slash-commands`
  (never relying on `--mode plan`). Treat this as policy-layer enforcement to be
  verified with disposable smoke tests, not as an OS read-only mount.
- `claude` `read-only` offers only `Read`, `Grep`, and `Glob` in `dontAsk` mode. Reads
  outside `--cwd` are denied and reported as `permission_blocked`, so keep briefs and
  review packages inside the worktree. This is enforced by the CLI, not by the OS.
- `claude` `workspace-write` runs Bash in an OS sandbox that can write to `--cwd`,
  `--add-dir` paths, and Claude Code's temporary directories. `Edit` and `Write` run
  outside that sandbox under `acceptEdits`, which denies paths outside the working
  directories. Bash itself is allowed without prompts, because Claude Code would
  otherwise ask about commands such as `echo "exit=$?"` even inside the sandbox.
  Network access from Bash is denied, so install dependencies before dispatch. A write blocked by the sandbox appears only as a failed command in the log.
- `claude` reports refused tool calls in `permission_warnings`. A sandbox that fails
  while the worker is running is also `permission_blocked`, even with exit `0`.
- Timeout cleanup covers members of the original process group. Descendants that
  move into another group or session can survive and their remaining output may
  be unavailable after the bounded wait.
- `opencode` has no sandbox of its own, so the adapter runs the whole worker inside
  `bwrap`: `/` read-only, a private `/tmp`, and a writable private profile that holds
  opencode's config, data, state and cache for that run and is deleted afterwards.
  The user's opencode directories stay read-only; the tools opencode downloaded
  (ripgrep, the PTY helper) are shared read-only. `workspace-write` adds `--cwd` and
  `--add-dir`; in `read-only` the worktree stays read-only. Network access stays open,
  including for `shell` when workspace-write enables it. A new PID namespace
  ends every process the worker started, including ones that called `setsid`.
- The profile's database is a copy with only the credential tables. A token that
  opencode refreshes during the run is not written back, so a provider that rotates
  refresh tokens may require a new login in the user's own opencode.
- `opencode` tools follow a generated agent that denies everything except `read`,
  `glob`, and `grep` (plus `edit` and `shell` for `workspace-write`) and denies paths
  outside `--cwd` and `--add-dir`. A refused call is `permission_blocked`. A write
  blocked by `bwrap` appears only as a failed command in the log.
- `opencode` retries rate limits and server errors without end. The adapter stops a
  rate limit at the third attempt (`quota_exhausted`) and other errors at the sixth
  (`failed`). `observed_model` is always `null`: no `opencode` event names the model.
