# Learnings

Verified 2026-12-17 with Claude Code 2.1.351, codex-cli 0.178.0 and agy 1.5.31.
The Claude and Codex entries come from the real CLIs pointed at a fake loopback
API with a temporary HOME and fake keys. No model was called.

## Quota errors

- **Claude (`-p --output-format json`)** exits `1` with `is_error: true`,
  `subtype: "success"`, `api_error_status: 429` and `terminal_reason:
  "api_error"`. Never use `subtype` as the success test.
  - Plan limit (OAuth): `result` is `You've hit your limit · resets 10:23am
    (America/Sao_Paulo)`. Docs list session, weekly, Opus and Sonnet variants.
  - Temporary throttle (OAuth) has the same status fields, but `result` says
    `Server is temporarily limiting requests (not your usage limit)`.
  - API key: `API Error: Request rejected (429) · ...`, with no reset time.
  - The result has no structured reset field, but `stream-json` also emits
    `rate_limit_event` with `rate_limit_info`: `status`, `resetsAt` (Unix seconds),
    `rateLimitType` (such as `five_hour`), and on live runs `unifiedWindows` with the
    utilization and reset of each window.
  - On a simulated OAuth plan limit, `status` is `rejected`. Successful live runs
    emit it with `allowed`, so its presence alone does not mean a limit. With an API
    key the event did not appear.
  - A temporary throttle also emits `status: "rejected"`, but without `rateLimitType`
    or `resetsAt`. Only `rejected` with `rateLimitType` means a plan limit.
- **Codex (`exec --json`)** exits `1` and emits `error` then `turn.failed`, each
  with only a message. Plan limit: `You’ve hit your usage limit. ... try again at
  10:22 AM.` (typographic apostrophe, local time, no timezone; other days include
  the date). Exhausted 429 retries: `exceeded retry limit, last status: 429 Too
  Many Requests`.
  - A limit tied to one model reads `You’ve hit your usage limit for <name>. Switch
    to another model now`. The 429 variant can include `Try again at <UTC time>`.
- **agy:** the quota error envelope is **unverified**. A fake `GEMINI_API_KEY`
  with `GOOGLE_GEMINI_BASE_URL` did not work: the CLI still asked for login.
  `agy usage --json` makes no model call and returns
  `command.data.groups[].buckets[]` with `remaining_fraction` and an optional
  UTC `reset_time`.

## Account identity (local, no model call)

- Claude: `claude auth status` prints JSON with `orgId` and `email`.
- Codex: `tokens.account_id` in `~/.codex/auth.json`.
- agy: `id_token_email` in `~/.gemini/antigravity-cli/antigravity-oauth-token`.

## Claude worker permissions

- `--permission-mode dontAsk --tools Read,Grep,Glob --setting-sources ""` removed
  Write and Bash even when user settings allowed them. Calls to removed tools do
  not appear in `permission_denials`.
- `dontAsk` denied a Read outside the working directory and listed it there.
- `acceptEdits` with `--permission-prompts none` denied Write outside the working
  directory and `echo x > ../escape.txt`, but ran `echo x > b.txt` inside it.
- `sandbox.enabled` with `failIfUnavailable` refuses to start without `socat`. It can
  also fail later (`Sandbox is required but failed to initialize`), and the run still
  ends as `success` with exit `0`. `delegate-cli` reports that as `permission_blocked`.
- With a working `socat`, sandboxed Bash could write to the working directory and
  `--add-dir`, not to the parent directory. It can write under `/tmp/claude-*`, so
  probes for escapes must run elsewhere (`/var/tmp` was used).
- A sandboxed run leaves an empty `.claude/` directory in the worktree. Git does not
  list it. Inside the sandbox, `git add -A` fails on masked files like `.bash_profile`.
- `--setting-sources ""` keeps the OAuth login in `.credentials.json` working. It also
  drops `CLAUDE.md`, so worker prompts must carry the project rules.
- `stream-json --verbose` adds the declared toolset and refused tool calls, which
  plain `json` omits. The served model is in `assistant.message.model`.
- `permission_denials` is structured and can be non-empty with exit `0`.
- `claude -p` runs from inside a Claude Code session without extra setup.

## Skill loading

- With the symlinks in a temporary HOME, both real CLIs loaded the skill body on
  explicit invocation (`/superpowers-hybrid`, `$superpowers-hybrid`). Neither sent
  its description or body to the model for an ordinary prompt. Codex accepts the
  `disable-model-invocation` field without error.
- The Claude Code Bash tool stops waiting for a foreground command after at most
  10 minutes by default, the same as the default `delegate-cli --timeout`.

## Live smoke

- 2026-12-17, Claude Code 2.1.351, alias `sonnet`: `read-only` and `workspace-write`
  passed with the subscription login and the installed `socat`. `observed_model`
  reported the full served model ID.
