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

## Implemented (phase 4)

- `bin/delegate-chain` wraps `delegate-cli`, which stays stateless. Only
  `quota_exhausted` moves the chain; any other status is returned unchanged.
- `on_quota` defaults to `ask`: stop at the first limit, including a temporary one,
  and return `next_candidate`. `auto` must be chosen by the user.
- `usage_limit` is saved as a cooldown until reset. `rate_limit` waits, retries the
  same agent once, then falls back. A wait above 300 s (configurable) skips the retry
  and is saved as a cooldown.
- Cooldown scope is harness + account, narrowed only with evidence: a Claude family, a
  Codex model, or the agy usage group that lists the model.
- The state stores a salted hash of the account, never an email or token. An
  unidentified account applies the cooldown to the whole harness.
- In `workspace-write`, the chain stops if the attempt changed any tracked, untracked
  or ignored file or HEAD, if the tree was not at BASE, or if it cannot be verified
  (no Git, or `--add-dir`). Nothing is reset.

## Implemented (phase 5)

- The controller never falls back by itself. The only exception to the ban lives inside
  `delegate-chain`, so every failure it returns still stops at Gate 3.
- Delegated steps before the plan use `.superpowers/hybrid/<date>-<topic>/`, ignored by
  its own `.gitignore`, because `sdd-workspace` requires an existing plan file.
- Config chains are proposals until approved at Gate 1. The controller then passes them
  as `--candidate`, so a later config edit cannot change the approved route.
