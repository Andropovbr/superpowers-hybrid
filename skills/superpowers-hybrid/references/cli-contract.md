# `delegate-cli` Contract Reference

`delegate-cli` is a stateless CLI invocation adapter on `PATH`. It performs no
routing, no Git operations, no ledger reads/writes, no scheduling, and no retries.

## Invocation Template

Write the filled Superpowers prompt (implementer, reviewer, or phase brief +
explicit no-subagent/no-recursion clause) to a file under `<workspace>/prompts/`,
then invoke:

```bash
delegate-cli \
  --harness <codex|agy|claude> \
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
- `claude` workers ignore user, project, and local settings, MCP servers, skills, and
  `CLAUDE.md`. Put the project rules that the worker needs in the prompt or brief.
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
- `quota_scope`: `account`, or `model:<name>` when the CLI names the limited model or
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
| `quota_exhausted` | `8` | Stop at Gate 3. Report `quota_kind`, `quota_scope`, `reset_at`, and whether the time is estimated. A writing worker may have left partial edits. |
| `invalid_output` | `7` | Stop at Gate 3. Do not treat `process_ok: true` as success; inspect `error` and `--log-file`. |
| `timeout` | `5` | Stop at Gate 3. The adapter sent termination to the original child process group and bounded the wait for its output. |
| `blocked_recursion` | `3` | Stop at Gate 3. Accidental nested delegation was intercepted. |
| `missing_binary` / `invalid_args` / `failed` | `4` / `2` / `1` | Stop at Gate 3 and report exact `error` and `--log-file`. `missing_binary` also covers the sandbox programs required by `claude` with `workspace-write`. |

## Sandbox and Isolation Caveat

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
  directories. Network access from Bash is denied, so install dependencies before
  dispatch. A write blocked by the sandbox appears only as a failed command in the log.
- `claude` reports refused tool calls in `permission_warnings`. A sandbox that fails
  while the worker is running is also `permission_blocked`, even with exit `0`.
- Timeout cleanup covers members of the original process group. Descendants that
  move into another group or session can survive and their remaining output may
  be unavailable after the bounded wait.
