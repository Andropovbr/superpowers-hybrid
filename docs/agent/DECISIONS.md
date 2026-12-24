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
  `/` read-only, a private `/tmp`, network kept, and a writable bind only for the
  worker's private profile (see "opencode worker profile"). `workspace-write` also binds `--cwd`
  and each `--add-dir`. In `read-only` the worktree stays read-only, so the OS backs
  the tool policy. Without `bwrap`, it returns `missing_binary` and does not launch.
- Workers pass `--standalone`, because the shared background service would ignore the
  worker's environment and config.
- Access is a generated agent in `OPENCODE_CONFIG_CONTENT` that starts with `* * deny`
  and allows only `read`, `glob`, `grep` (plus `edit` and `shell` for
  `workspace-write`), with `external_directory` denied. It is the only agent the
  worker's config defines.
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
- `delegate-cli` reads opencode's stdout as it arrives. It stops the worker at the third
  `provider.rate-limit` attempt (`quota_exhausted`, `rate_limit`) and at the sixth
  attempt of any other retried error (`failed`). Both limits are constants.
- opencode's own error types decide the quota kind. Usage-limit types use the scope
  `provider:<id>`, except `provider.model-budget-limit`, which uses `model:<id>`.
- `--archived` keeps worker sessions out of opencode's session lists; they still go to
  its database. `--title` is fixed so no title request reaches the model.

## opencode chain and smoke (phases 4-5, 2026-12-18)

- `delegate-chain` reads no account identity for opencode: its auth file holds only
  credentials per provider. Scopes are compared literally, without normalization: a
  `provider:<id>` cooldown covers every candidate whose model starts with `<id>/`; a
  `model:<provider/model>` cooldown covers that model in every `#variant`.
- The opencode read-only smoke accepts refusals in the log or, when the model never
  tried the absent tools, the merged rules from `opencode debug agents` for the same
  config the adapter builds. This mirrors the declared-toolset evidence for Claude.
- The opencode and Claude write probes ask the shell to write under `/var/tmp`
  (outside opencode's private `/tmp`). They pass only when that command's own output
  shows `Read-only file system`; an absent file with any other output, or no
  attempt, is inconclusive. `debug agents` for the read-only evidence runs in the
  worker's own sandbox, profile and environment.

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

## opencode worker profile (review fixes, 2026-12-18)

- opencode loads plugins and starts local MCP servers from its config at startup,
  before any permission rule. A real run showed six such probes executing in the
  worker (global config plugin and MCP, global `plugins/` dir, project config plugin
  and MCP, project `.opencode/plugins/`). So each worker run gets a private profile
  under the system temp dir, bound writable into `bwrap` and deleted afterwards:
  `XDG_*` and `OPENCODE_CONFIG_DIR` point into it, `OPENCODE_DISABLE_PROJECT_CONFIG=1`,
  `OPENCODE_DISABLE_CLAUDE_CODE=1`, and every other `OPENCODE_*` variable except a
  small keep-list is dropped. `/etc/opencode` is masked when present.
- Its config holds only the provider keys from the user's global config files,
  `OPENCODE_CONFIG` and `OPENCODE_CONFIG_CONTENT`, plus the worker agent. Project
  providers are dropped, because a provider names a package to load.
- Stored credentials live in opencode's database (V2 migrated `auth.json` into it). The
  profile gets a SQLite backup of it with every table emptied except `credential`,
  `env_secret`, `account*`, `control_account` and `migration`. Rejected: binding the
  real database writable (the reported problem) or read-only (opencode must write).
  Trade-off: refreshed OAuth tokens are not written back.
- Disabling project config also drops the project's `AGENTS.md`. It is text, so the
  adapter passes the `AGENTS.md` files from the repo root to `--cwd` in `instructions`.
- An opencode run is `completed` only if its last step (each step is its own
  `messageID`) finished with `stop` and has text; preceding steps that ended in
  `length` are joined as continuations. Earlier-step text is never the answer.
- The installer resolves opencode links and `--init-config` under `XDG_CONFIG_HOME`
  when it is absolute, else `~/.config`, the same rule the skill and `delegate-chain`
  use. An explicit `--home` ignores the caller's `XDG_*`, as it already did for agy.

## SH-01: stable installation and lifecycle

Approved and implemented through Stage C, checkpoint `45257dd`.

- Materialize committed Git snapshots into versioned release directories
  under the Hybrid data root. Respect absolute XDG_DATA_HOME; explicit
  --home ignores inherited XDG settings.
- Verify release inventory, file contents and modes. Never overwrite an
  invalid existing release or install dirty checkout content.
- Use a relative current symlink and six managed global links through it.
  Preserve lexical indirection rather than resolving links to a release.
- Migrate recognized legacy links only. Refuse unrelated or ambiguous paths.
- Preserve user configuration and retained releases during uninstall.
- Upgrade and rollback are explicit. Rollback uses installed releases
  without requiring the development checkout or Git.
- Keep state.json limited to schema version, active commit and previous commit.
- Selecting the validated active release is a no-op.
- Keep transaction.json recovery limited to upgrade and rollback.
- After journal publication, stop and preserve evidence on failure rather
  than attempting an automatic synchronous rollback.
- Observe current and state independently, using exact recorded values.
  A/A finalizes at A; B/A restores current to A and finalizes;
  B/B finalizes at B; A/B blocks.
- Unknown, foreign, missing or uninspectable artifacts block where required
  by recovery policy. A journal is not permission to overwrite them.
- Recovery never rewrites state or repairs unrelated links.
- Dry-run and recovery classification do not mutate lifecycle artifacts.
- Assume serial operator execution. Do not claim concurrent safety,
  whole-installation atomicity or proven power-loss durability.
- No new runtime dependencies or automatic release cleanup.

## SH-01: approved Antigravity policy (D-01 through D-06)

Approved before the D.3 isolated experiments.

- D-01: synchronize Antigravity only after successful local lifecycle
  completion. External failure preserves the completed local release and
  is reported explicitly. No automatic local rollback.
- D-02: preserve the local journal and state.json contracts. Recovery
  remains local; do not claim global atomicity.
- D-03: provide an independent sync-agy command. Validate the active
  release, respect pending-journal guards, support dry-run and do not
  modify local lifecycle artifacts.
- D-04: distinguish verified synchronization, divergence, absence,
  disabled state, unavailable executable, unverified identity, errors
  and explicit skip. Exact result schema remains to be finalized.
- D-05: default regression must be offline. Real Antigravity validation
  requires explicit opt-in. Use test doubles and bounded subprocesses.
- D-06: establish filesystem and network isolation before real experiments.
  No personal plugin operations, model calls, paid validation, automatic
  retries, fallback or direct manipulation of the real plugin store.

D.3 experimental acceptance does not approve additional D.4 policies.
See SH-01-ANTIGRAVITY.md for pending decisions and proposed contracts.
