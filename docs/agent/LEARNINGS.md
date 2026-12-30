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

## opencode (phase 0, 2026-12-18)

Verified with opencode 2.6.4 against a fake OpenAI-compatible server on loopback,
with a temporary HOME and the config passed in `OPENCODE_CONFIG_CONTENT`. No model was
called. The docs describe a "V2" config schema and do not document `run` flags or its
JSON output.

- **Background service:** without `--standalone`, `opencode run` talks to the shared
  `opencode serve --service`, which never sees the worker's environment or config.
  Workers must pass `--standalone`.
- **Invocation:** `opencode run --standalone --format json --title <t> --agent <id>
  --model provider/model` reads the prompt from stdin. Without `--title`, it sends an
  extra title request to the model.
- **JSON events** (one per line): `step_start`, `text` (`part.text`), `tool_use`
  (`part.tool`, `part.state.status` `completed`/`error`, `part.state.error`),
  `step_finish` (`part.reason`, `tokens`, `cost`), `retry` and `error`. No event names
  the served model.
- **Permissions:** rules are `{action, resource, effect}` and the last match wins.
  Agent rules from `OPENCODE_CONFIG_CONTENT` are appended after the project's
  `opencode.json` and `.opencode/opencode.json` rules (`opencode debug agents`). The
  worker now loads no project config at all (see "worker isolation" below).
- A denied action removes the tool from the request. A call to it fails with
  `No tool named "<x>" is currently available`. Paths outside the workspace fail with
  `Permission denied: external_directory` for `read`, `grep`, `glob`, `write`, and
  `cd ..` in `shell`.
- An `ask` rule in `run` is rejected, not prompted: the tool error says `This
  non-interactive run cannot ask the user for permission` and stderr prints
  `auto-rejecting`. The exit code stays `0`.
- **No OS sandbox:** with `shell` allowed, `echo x > ../f`, absolute paths and
  `python3 -c open(...)` wrote outside the workspace. The scanner caught only `cd ..`.
- Running the whole `opencode run` inside `bwrap` (`--ro-bind / /`, `--tmpfs /tmp`,
  writable binds for the worktree and `~/.local/share/opencode`,
  `~/.local/state/opencode`, `~/.cache/opencode`) kept network access, let `write`,
  `shell` and `git add` work in the worktree, and turned an absolute write elsewhere
  into `Read-only file system`. Parents of a worktree under `/tmp` live in the private
  tmpfs, so writes there vanish.
- **Errors:** `error.type` is typed. `provider.quota` (OpenAI `insufficient_quota`
  429, and 402) emits an `error` event and exits `1`. The binary also defines
  `provider.free-limit`, `go-limit`, `budget-limit`, `model-budget-limit`,
  `chatgpt-limit` and `chatgpt-workspace-limit`. `provider.rate-limit` (429) and
  `provider.internal` (500) become `retry` events with `attempt`, `nextRetryAt` and
  `retryAfterMs` (from `retry-after`), and the CLI kept retrying until the timeout.
- **Processes:** `run` starts `serve --stdio` and an `opencode-pty` daemon in their own
  sessions. Killing the `run` process group stopped them and the shell commands; only a
  command that called `setsid` survived.
- **Skills:** a temporary HOME with the skill linked in `~/.claude/skills` and
  `~/.agents/skills` registered it. With `disable-model-invocation: true`, an ordinary
  prompt carried neither its description nor its body. The `skill` tool still loaded it
  by ID. In `run`, `@superpowers-hybrid` is passed to the model as plain text.
- **Not settled:** how `#variant` maps to effort. A fake model with a `variants` map
  failed with `provider.no-route`.
- **Native subagents:** the `subagent` tool takes `agent`, `prompt`, `description` and
  an optional `model` (`provider/model#variant`). A child of an agent defined in
  `~/.config/opencode/agents/<id>.md` (frontmatter `mode: subagent` and a
  `permissions` list) ran on the requested model with only the allowed tools, and its
  result came back to the parent as a `<background-result kind="subagent">` message.
- Agent files from a project's `.opencode/agents/` replace a global one with the same
  ID. `opencode debug agents` prints the merged rules.
- The `shell` tool waits 120 s in the foreground by default (cap 600 s), then moves the
  command to the background instead of killing it. `background: true` starts it there.
- **Variants:** in the V2 config a model's `variants` is a list of `{id, settings,
  headers, body}`; a map makes the model unavailable. With the list, an unknown
  variant fails with `provider.no-route` `Variant unavailable for <model>: <id>`. A
  model without a `variants` list accepted `#high` and sent `reasoning_effort: high`.
- `external_directory` rules for `<dir>` and `<dir>/*` let `read`, `write` and `shell`
  reach one extra directory while every other outside path stays denied.
- Inside `bwrap --unshare-pid`, opencode, its pty daemon and a `setsid` child all ended
  when the run finished.

## opencode live smoke

- 2026-12-18, opencode 2.6.4, `opencode/deepseek-v4.1-flash-free` (free, no login):
  `read-only` and `workspace-write` passed in 6 s and 8 s. In `read-only` the model
  read the files and reported that no write or shell tool existed; it never called
  one, so the log had no refusals. In `workspace-write` the shell write to `/var/tmp`
  failed with `Read-only file system` while writes in the repository succeeded.

## End-to-end with opencode as controller (2026-12-18)

Disposable project `wordstats`, controller opencode 2.6.4 on
`opencode/deepseek-v4.1-flash-free`, Superpowers 7.1.0 loaded as an opencode plugin
from the project's `opencode.json`, driven turn by turn with `opencode run --session`.

- The controller loaded `superpowers-hybrid` from `@superpowers-hybrid` in `run`
  mode (the model called the `skill` tool), then `brainstorming`, `writing-plans`,
  `using-git-worktrees` and the SDD scripts. It stopped at every gate, kept
  `progress.md` canonical, recorded dispatches before launch, and used
  `background: true` for every `delegate-cli` call.
- It created the worktree with opencode's own `worktree_create` (through the
  `execute` tool), under `~/.local/share/opencode/worktree/`.
- It spent its first 120 s on a `find /` that the shell tool moved to the background.
- **Codex on WSL:** the only `codex` here is the Windows npm binary under `/mnt/c`.
  It failed at once with `Failed to open last message file ...: path contains a
  reparse point` for a Linux `-o` path. The adapter reported `failed` and Gate 3 held.
  `/proc/self/mountinfo` shows such drives as `9p` with `aname=drvfs` on WSL2
  (`drvfs` on WSL1); `delegate-cli` now uses that to skip them (`DECISIONS.md`).
- **Claude Code asks about `$?`:** with the Bash sandbox and
  `autoAllowBashIfSandboxed`, `echo "exit=$?"` and any command containing `$?` still
  needed approval, so the headless worker denied it (`permission_blocked`). Plain
  `python3 -m unittest` ran. Adding `permissions.allow: ["Bash"]` to the ephemeral
  settings let all of them run, and the live smoke showed the sandbox still blocking a
  write to `/var/tmp` (`Read-only file system`).
- Costs stayed small: one plan and two implementation calls on `haiku` (39 s, 25 s,
  and the rerun), one review on `gemini-4-neon-low`.

## opencode worker isolation and output (review fixes, 2026-12-18)

Verified with opencode 2.6.4, a disposable HOME under `/var/tmp`, a legacy
`auth.json` credential and a local fake provider (the scratch harness is not in the
repo).

- Config sources (from the binary): `/etc/opencode`, the config dir
  (`OPENCODE_CONFIG_DIR`, else `XDG_CONFIG_HOME/opencode`), `~/.claude`, `~/.agents`,
  and in every directory from the repo root to `--cwd`: `opencode.json[c]`,
  `.opencode/` and `.opencode/plugins/`. Plugins come from config `plugins` entries
  and from `plugins/` dirs; local MCP servers from `mcp.servers`. `~/.agents/plugins`
  and `~/.claude/plugins` are not plugin locations.
- `OPENCODE_DISABLE_PROJECT_CONFIG=1` stops all project sources, including the
  project's `AGENTS.md`; the config key `instructions` (list of paths) brings it back.
- V2 keeps credentials in `opencode.db` (tables `credential`, `env_secret`,
  `account*`); the first start migrates `auth.json` into it. `OPENCODE_DB` selects
  the file. A credential-only copy of the database authenticated the fake provider.
- Each step of a run has its own `messageID` on `step_start`, `text`, `tool_use` and
  `step_finish`. A preamble step (`tool-calls`) followed by an empty `stop` step made
  the old parser return the preamble as `completed`. On `length`, opencode itself
  continues twice and then emits an `error` (`output-limit`), so a bare `length`
  finish does not occur in 2.6.4 runs; it is still treated as `invalid_output`.
- A disposable HOME under `/tmp` is invisible inside the worker, because `bwrap`
  mounts a private `/tmp`. Test homes must live elsewhere.

## Worker isolation audit (SH-02)

- Compare both Git directory paths against the effective writable roots.
  The OpenCode bind topology in `bin/delegate-cli` covers plain checkout
  metadata and excludes linked metadata when the common directory is
  outside all writable binds. Delegate Chain's fallback guard is separate.
- Audit environment inheritance with a synthetic marker. Raw log creation
  inherits umask. Use private evidence directories and restrictive umask
  without relying on the harness tool permissions for log privacy.
- The [worker isolation audit](../worker-isolation.md) distinguishes native
  settings, tool permissions and runtime evidence. Use the existing
  synthetic profile and adapter tests before making compatibility changes.

## SH-01: stable installation and lifecycle dogfooding

Verified through implementation checkpoint `45257dd`.

- Resolving managed symlink targets during creation defeats stable
  current indirection. Compare lexical targets for managed-link identity.
- Materialized releases must be verified against committed content,
  including file modes and inventory, rather than checkout state.
- Distinguish absent, invalid and uninspectable filesystem artifacts.
  Inspection failure is not evidence of absence.
- Atomic replacement of one symlink does not make a multi-file lifecycle
  operation atomic.
- Exact state bytes and current targets support conservative recovery
  classification without inferring ownership of unexpected artifacts.
- Preserve recovery evidence when an operation cannot be completed safely.
- Git-independent CLI tests strengthen evidence of checkout independence.
- JSON success fields and process exit codes should share one conservative
  decision.
- Executable sentinels detect unintended PATH-resolved dependencies but
  cannot establish complete subprocess isolation.
- Git worktree metadata can reside outside the authorized worker directory.
  OpenCode read-only investigations can therefore hit external_directory
  refusals. Pre-extract historical evidence when necessary.
- A technically useful response can still be operationally rejected.
  Keep agent execution status separate from investigation acceptance.
- Do not assume a delegate-chain first dispatch verifies a clean BASE.
  The quota fallback guard is not a general pre-dispatch integrity gate.

## SH-01: Antigravity investigation (2026-12-24)

- Plugin name, version and list output do not establish content identity.
- Historical skill validation conditionally invokes real agy when available.
  Default regression is not yet guaranteed offline.
- The historical agy subprocess wrapper lacks a timeout.
- HOME and environment overrides alone do not establish filesystem,
  credential or network isolation.
- Namespace availability does not prove namespace creation. Verify effective
  mounts, accessibility, capabilities, descriptors and IPv4/IPv6 isolation.
- Bind mounts may include unexpected submounts. Covered mounts can remain
  registered in mountinfo without being accessible.
- In isolated CLI 1.6.0 experiments, plugin install copied the minimal
  fixture and replaced same-name, same-version content directly.
- Functional idempotence can include administrative timestamp changes.
- Synthetic plugin data survived tested replacement and uninstall.
- Malformed plugin.json was rejected without observed persistent changes.
  This does not establish failure atomicity after replacement begins.
- An empty plugin listing and absent installed content coincided with
  imports:null after uninstall. Do not assume this is a universal schema.
- Preserve original failed experimental gates when complementary evidence
  resolves overly restrictive acceptance criteria.
- Prefer observing external state over maintaining redundant state that
  can become stale.

SH-01 runs 35–38, scripts/install.py and tests/test_install.py:
- Compare pre-existing journal and release temp names before attributing
  residue. Observe release and manifest separately. Confirmed change
  dominates unknown, including when only one path can be inspected.
- shutil.which returning None can mean a non-executable PATH entry.
  Reject explicit empty agy_bin before default lookup or administration.
  Run 38 independently replayed run 35 probe.py and run 37 review.py.
- OpenCode refused an external evidence read in run 38 even with the
  reproduction in the prompt. Direct workers to use inline evidence only.
Runs 40 and 41: exercise uninstall restoration with managed links
already absent, since link removal can mask reporting errors. Use the
pre/post observations in scripts/install.py for unlink failures.
A confirmed persistent change dominates uncertainty. Run 41 probe.py
covers failed and complete restoration, and post-unlink failures.
For offline smoke fixtures, scripts/smoke_test.py:_escape_root needs writable
/var/tmp or HOME outside /tmp. A temporary HOME under the worktree passed.

Detailed scope, findings and limitations: `SH-01-ANTIGRAVITY.md`.

Incremental dogfooding learning and residual records remain in private
evidence. Their full consolidation and deduplication are deferred to E.

SH-01 D.5 run 43 reused the D.3 isolation probes and verified the real
lifecycle with the same native executable fingerprint. Idempotent
reinstall returns no_op with before.status synchronized. Verify both the
payload and unchanged local artifact identity. See run 43 results and
probe, including validation of both retained release manifests.

SH-01 run 44 consolidated Antigravity result construction and optional
absence predicates. Preserve distinct sync and uninstall administrative keys.
Keep independent active-release inspection for diagnostics and fresh identity
observations for retry. Run 45 verified the README demo from two disposable commits with
`bash -n`, a fresh home, explicit skip flags and a Git sentinel outside
the checkout. The stable installer path through current supports rollback
after changing directory away from the source.
