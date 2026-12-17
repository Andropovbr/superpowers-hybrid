# Decisions

Approved by the user on 2026-12-17 for the Claude and quota-fallback work.

## Implemented (phase 1)

- The Claude Code skill is a symlink in `~/.claude/skills`, with no Claude plugin
  manifest. A plugin would add a second, namespaced copy of the same skill.
- `disable-model-invocation: true` keeps activation explicit on Claude Code, like
  `allow_implicit_invocation: false` on Codex.
- Claude models are routed by alias. There is no listing command, so full IDs are
  `unverified`.
- Background dispatches are recorded in `hybrid-session.md` before launch, so a
  resumed session does not dispatch the same scope twice.

## Implemented (phase 2)

- Claude `workspace-write` requires the Bash sandbox. Without `bwrap` or `socat`,
  `delegate-cli` returns `missing_binary` (exit 4) and does not launch the worker.
- Claude workers run with a fixed toolset and without user, project, or local
  settings, so a permissive user configuration cannot widen the requested access.
- `delegate-cli` removes `CLAUDE_CODE_RETRY_WATCHDOG` from the worker environment
  because it waits for a usage limit to reset instead of reporting it.

## Implemented (phase 3)

- `quota_exhausted` (exit 8) carries `quota_kind`: `usage_limit` or `rate_limit`. A
  reset time without a timezone is local time, plus one day if it has passed. If it
  cannot be read, a configurable default is used with `retry_after_estimated: true`.
- Detection reads only failure messages and limit events written by the CLI. The agy
  patterns are marked unverified.
- A limit takes precedence over an earlier tool denial because it ended the run. The
  denial stays in `permission_warnings`.

## Pending implementation

- **Phase 4:**
  - `usage_limit`: cooldown until reset, then fallback.
  - `rate_limit` or overload: wait `retry_after` or 60 s (configurable), retry the
    same agent once, then fall back.
  - Cooldown scope is harness + account, narrowed to a model or family only with
    evidence.
  - Detect partial edits by comparing `git status --porcelain --ignored` before and
    after the attempt, in addition to the comparison with BASE.
  - Check `agy usage --json` before dispatch and skip agy if it is exhausted.
