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

## opencode (approved 2026-12-18)

- `delegate-cli` runs the whole `opencode run` inside `bwrap` in both access modes:
  `/` read-only, a private `/tmp`, network kept, and writable binds only for
  opencode's data, state and cache directories. `workspace-write` also binds `--cwd`
  and each `--add-dir`. In `read-only` the worktree stays read-only, so the OS backs
  the tool policy. Without `bwrap`, it returns `missing_binary` and does not launch.
- Workers pass `--standalone`, because the shared background service would ignore the
  worker's environment and config.
- Access is a generated agent in `OPENCODE_CONFIG_CONTENT` that starts with `* * deny`
  and allows only `read`, `glob`, `grep` (plus `edit` and `shell` for
  `workspace-write`), with `external_directory` denied. The project cannot widen it,
  because agent rules from that variable come last.
- No `--auto`: an `ask` rule is then rejected and reported, never approved.

## opencode as controller (phase 1, 2026-12-18)

- The installer adds a third skill link, `~/.config/opencode/skills/superpowers-hybrid`.
  opencode already reads the Claude and Codex links, but the native one survives
  `OPENCODE_DISABLE_CLAUDE_CODE`. The same skill in three sources registers once.
- Native read-only subagents use `hybrid-reader`, an agent file in
  `opencode/agents/` that the installer links into `~/.config/opencode/agents/`.
- Native opencode writers are not offered by default: without an OS sandbox they go
  through `delegate-cli`. A native writer needs the human to accept the limit at Gate 1.
- `AGENTS.MD` was renamed to `AGENTS.md`, the name agents look for on a case-sensitive
  filesystem. The repo root is also the agy plugin root, so `agy plugin validate
  --strict` now warns that this file is a misplaced plugin rule. The skill test reads
  `--json` and accepts only that warning.

## opencode worker (phase 2, 2026-12-18)

- `bwrap` adds `--unshare-pid` and `--die-with-parent`, and no `--new-session`, so a
  timeout still reaches the whole worker through its process group and the PID
  namespace ends descendants that called `setsid`. Network stays shared.
- In `read-only` the worktree is bound read-only on top of the private `/tmp`, because
  a worktree under `/tmp` would otherwise disappear inside the sandbox.
- `--effort X` becomes `--model provider/model#X`. A `#` in `--model` together with
  `--effort` is `invalid_args`.
- The worker agent also denies `.env` reads (opencode's default asks, which `run`
  rejects anyway) and allows each `--add-dir` through `external_directory`.
- An existing `OPENCODE_CONFIG_CONTENT` is merged, not replaced, so a user who defines
  providers there keeps them. Anything but a JSON object is `invalid_args`.
- `delegate-cli` reads opencode's stdout as it arrives. It stops the worker at the third
  `provider.rate-limit` attempt (`quota_exhausted`, `rate_limit`) and at the sixth
  attempt of any other retried error (`failed`). Both limits are constants.
- opencode's own error types decide the quota kind. Usage-limit types use the scope
  `provider:<id>`, except `provider.model-budget-limit`, which uses `model:<id>`.
- `--archived` keeps worker sessions out of opencode's session lists; they still go to
  its database. `--title` is fixed so no title request reaches the model.

## opencode chain and smoke (phases 4-5, 2026-12-18)

- `delegate-chain` reads no account identity for opencode: its auth file holds only
  credentials per provider. A `provider:<id>` cooldown covers every candidate whose
  model starts with `<id>/`; a `model:` cooldown covers only that exact model.
- The opencode read-only smoke accepts refusals in the log or, when the model never
  tried the absent tools, the merged rules from `opencode debug agents` for the same
  config the adapter builds. This mirrors the declared-toolset evidence for Claude.
- The opencode write probe asks the shell to write under `/var/tmp` (outside the
  private `/tmp`). It passes only if the log shows the attempt and no file appears;
  without the attempt it is inconclusive.

## After the opencode end-to-end test (2026-12-18)

- Claude `workspace-write` adds `permissions.allow: ["Bash"]` to its ephemeral
  settings. The sandbox (`allowUnsandboxedCommands: false`) stays the boundary;
  without the rule, commands such as `echo "exit=$?"` were denied in headless runs.
- The write smoke for Claude now also tries a shell write to `/var/tmp` with a `$?`
  check, as the opencode one does, so a regression in either shows up.
- Superpowers for an opencode controller is loaded as a plugin through
  `opencode.json` (the documented V2 form). In the test it lived in the disposable
  project's config; the global opencode config was left untouched.
- `resolve_binary` skips executables on a Windows drive mount and returns them
  separately; with no Linux one, `delegate-cli` reports `missing_binary` naming them
  and never launches. Detection reads `/proc/self/mountinfo` (longest matching mount,
  type `drvfs` or `aname=drvfs`) rather than the `/mnt/` prefix, which `wsl.conf` can
  change. `delegate-chain` status queries also skip them.
