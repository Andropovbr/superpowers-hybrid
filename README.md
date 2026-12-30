# superpowers-hybrid (V1)

Minimal, globally installable complementary layer over **Superpowers** enabling
human-gated delegation between **Codex**, **Antigravity (`agy`)**, **Claude Code**,
and **opencode** on Linux/WSL. Any of the four can be the controller or a worker.

Superpowers remains completely untouched and continues to own brainstorming,
planning, git worktrees, TDD, briefs, review packages, verification, and the
canonical `progress.md` ledger.

In a hybrid run, the controller prepares the worktree and records the base
commit. Delegated implementers edit, test, and report. The controller verifies
the changes before staging and committing them. Independent review uses the
resulting Superpowers commit ranges and artifacts.

## Architecture Boundary

- **`skills/superpowers-hybrid/`** — Single canonical skill source shared by
  Codex (symlink in `~/.agents/skills/superpowers-hybrid`), Claude Code (symlink in
  `~/.claude/skills/superpowers-hybrid`), opencode (symlink in
  `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/superpowers-hybrid`), and Antigravity (native plugin via
  root `plugin.json`). Handles dynamic model discovery,
  session review frequency (`per-task`, `per-group`, `final-only`), human gates,
  and ledger-compatible resumption (`hybrid-session.md` alongside untouched
  `progress.md`).
- **`opencode/agents/hybrid-reader.md`** — Read-only agent for opencode native
  subagents, linked into `${XDG_CONFIG_HOME:-~/.config}/opencode/agents/`. The installer
  follows `XDG_CONFIG_HOME` (when absolute) for these links and for `--init-config`,
  except with an explicit `--home`.
- **`bin/delegate-cli`** — Stateless Python 3.10+ stdlib CLI invocation adapter
  linked once into `~/.local/bin/delegate-cli`. Performs **no** routing,
  **no** Git commands, **no** ledger access, **no** scheduling, and **no**
  automatic retries/fallbacks/escalations. Separates raw logs (`--log-file`) from
  clean output (`--output-file`), cleans up child process groups on timeout, and
  distinguishes `process_ok` from `agent_response_ok`.
- **`bin/delegate-chain`** — Runs `delegate-cli` along an approved, ordered chain of
  `(harness, model, effort)`. Moves to the next agent **only** when a usage quota is
  exhausted, and keeps cooldowns in `~/.local/state/superpowers-hybrid/`.
- **`scripts/install.py`** — Idempotent global installer/uninstaller for Linux/WSL.
- **`scripts/smoke_test.py`** — Opt-in manual disposable-directory smoke test
  to empirically verify real `read-only` and `workspace-write` CLI isolation.

## Global Installation (Linux/WSL)

The installer is Linux/WSL only. It installs from committed Git snapshots,
never from the working tree: it materializes and validates a release under the
Hybrid data root (`${XDG_DATA_HOME:-~/.local/share}/superpowers-hybrid`),
uses a relative `current` symlink, manages six stable links, and records
`state.json` with `schema_version`, `active_commit` and `previous_commit`.
Uncommitted or dirty development checkout content is never installed; release
inventory, file contents and modes are verified, and foreign or ambiguous
paths are refused rather than overwritten. Managed links keep stable lexical
indirection through `current` instead of pointing directly at a release.

Install once from this repository. The default pins its committed `HEAD`.

```bash
python3 scripts/install.py install
```

To select a specific release, pass `--commit` with its full commit SHA.
Use `--init-config` to seed a Hybrid config without model names.

Run `upgrade` from a Git checkout containing the target commit. For rollback
without the checkout or Git, call the installer through the stable pointer.
Use the same data-home setting used for installation.

```bash
stable_installer="${XDG_DATA_HOME:-$HOME/.local/share}/superpowers-hybrid/current/scripts/install.py"
python3 "$stable_installer" rollback --skip-agy-plugin
```

Omit `--skip-agy-plugin` when you intend to synchronize Antigravity. The
stable installer also supports `status`, `sync-agy`, `recover --dry-run`
and `uninstall`.

- **Stable pinning and release selection:** `install` and `upgrade` default to
  the repository's committed `HEAD` snapshot and accept `--commit` with a full
  canonical commit SHA. Selecting the already active validated release is a
  no-op. `rollback` uses the recorded `previous_commit` by default (or an
  explicit `--commit`) and works offline from retained installed releases
  without the development checkout or Git. Retained releases are not removed
  automatically.
- **Upgrade and recovery:** `upgrade` and `rollback` use `transaction.json`
  recovery boundaries and stop with evidence preserved if publication or
  verification fails. `recover` remains local only and never launches
  Antigravity. `--dry-run` previews lifecycle operations without mutating local
  artifacts or launching Antigravity.
- **Antigravity synchronization:** After successful local completion, `install`,
  `upgrade` and `rollback` synchronize the plugin from the validated active
  release; `sync-agy` performs that check independently and respects pending
  transaction guards. External synchronization failure is reported separately
  while preserving the completed local release; there is no automatic rollback
  or retry. Use `--skip-agy-plugin` (alias `--skip-agy`) on `install`,
  `upgrade`, `rollback`, `uninstall` or `status` for explicit skipping.
- **Uninstall:** Removes managed links, the `current` pointer and `state.json`
  while retaining releases and user configuration. Unless skipped, uninstall
  checks verified Antigravity identity, uses the supported `plugin uninstall`
  command, and verifies absence afterward; external failure is reported
  separately and can be retried manually even when local artifacts are already
  absent.
### Practice with a disposable home

From a checkout, set `UPGRADE_COMMIT` to the full SHA of a different commit
that contains the stable installer. This example starts from the current
committed `HEAD`, uses a fresh home, and skips Antigravity throughout. It
changes directory before rollback to show which installer works without a
checkout. The final command prints the disposable directory, which retains
both releases after uninstall.

```bash
(
  set -eu
  : "${UPGRADE_COMMIT:?Set UPGRADE_COMMIT to the target commit SHA}"
  initial_commit=$(git rev-parse HEAD)
  test "$initial_commit" != "$UPGRADE_COMMIT"
  demo_home=$(mktemp -d)
  python3 scripts/install.py install --home "$demo_home" --commit "$initial_commit" --skip-agy-plugin
  python3 scripts/install.py upgrade --home "$demo_home" --commit "$UPGRADE_COMMIT" --skip-agy-plugin
  cd "$demo_home"
  stable_installer="$demo_home/.local/share/superpowers-hybrid/current/scripts/install.py"
  python3 "$stable_installer" rollback --home "$demo_home" --skip-agy-plugin
  python3 "$stable_installer" status --home "$demo_home" --skip-agy-plugin
  python3 "$stable_installer" uninstall --home "$demo_home" --skip-agy-plugin
  printf 'Disposable home retained at %s\n' "$demo_home"
)
```

Migrating an existing global installation requires a separate installer
invocation and explicit authorization from the machine owner.

## Activation and Configuration Precedence

- **Explicit activation by default:** Codex loads the skill only on explicit
  invocation (`allow_implicit_invocation: false`); Antigravity supports explicit
  opt-in plus native `agy plugin disable/enable superpowers-hybrid`; Claude Code
  loads it only when you type `/superpowers-hybrid`
  (`disable-model-invocation: true`). opencode honors the same field: the skill is
  hidden from the model's list. Mention `@superpowers-hybrid` in your prompt; the
  model then loads it with its `skill` tool.
- **Precedence:** Session prompt (`superpowers-hybrid on|off`, routing, review
  frequency) > optional `<repo>/.superpowers-hybrid.json` > optional
  `${XDG_CONFIG_HOME:-~/.config}/superpowers-hybrid/config.json` > skill defaults.

## Quota Fallback

When an agent reaches its usage limit, a step can continue with the next agent in an
approved chain. Any other failure still stops for a human decision.

Add chains to either config file, replacing each placeholder with a model that your CLI
offers. `effort` is optional:

```json
{
  "on_quota": "ask",
  "fallback_chains": {
    "brainstorm": [
      { "harness": "claude", "model": "<claude-alias>" },
      { "harness": "codex", "model": "<codex-model-id>", "effort": "high" }
    ],
    "plan": [
      { "harness": "codex", "model": "<codex-model-id>", "effort": "high" },
      { "harness": "claude", "model": "<claude-alias>" }
    ],
    "implement": [
      { "harness": "codex", "model": "<codex-model-id>", "effort": "medium" },
      { "harness": "claude", "model": "<claude-alias>" },
      { "harness": "opencode", "model": "<provider-slash-model>" },
      { "harness": "agy", "model": "<agy-model-id>" }
    ],
    "review": [
      { "harness": "agy", "model": "<agy-model-id>" },
      { "harness": "codex", "model": "<codex-model-id>", "effort": "high" }
    ]
  }
}
```

- **`on_quota: "ask"`** (default) stops at the first limit and names the next agent.
  **`"auto"`** continues without asking.
- **Read-only steps** can always fall back. With **`workspace-write`**, the next agent
  starts only if the worktree is still identical to the base commit. Partial edits are
  left in place for you to decide.
- **Temporary overload** gets one wait and one retry with the same agent first.
- **Gates 1–3** still apply. The skill presents the chains for approval.

Preview what a step would use, without calling a model:

```bash
delegate-chain --step review --dry-run --access read-only --cwd . \
  --prompt-file prompt.md --output-file out.md --log-file run.log
```

## Automated Tests (Offline)

Runs completely offline with fake CLI stubs (zero paid model calls, zero global
state modified):

```bash
python3 -m unittest discover -s tests -v
```

## Opt-In Live Smoke Tests (Manual)

Validates real `read-only` isolation and `workspace-write` execution inside a
disposable `/tmp` Git repository (requires an explicit `--model` argument):

```bash
python3 scripts/smoke_test.py --harness agy --model <model-id> --mode all
python3 scripts/smoke_test.py --harness codex --model <model-id> --mode all
python3 scripts/smoke_test.py --harness claude --model <alias-or-model-id> --mode all
python3 scripts/smoke_test.py --harness opencode --model <provider/model> --mode all
```

Use `--keep-temp` to retain the disposable repositories and raw logs for
inspection. A read-only result is inconclusive if the log lacks tool evidence
for any of the three blocked writes. Both failed and inconclusive probes make the
command exit nonzero. For Claude Code, the evidence is the read-only toolset that the
CLI declares, because the write tools are removed. Its write probe also checks a
sandboxed shell write and needs `bubblewrap` and `socat`. opencode does not declare its
toolset, so its read-only evidence is a refusal in the log or, failing that, the merged
worker rules that `opencode debug agents` reports, run in the worker's own sandbox and
profile. The write probes of both also ask the shell to write outside the repository,
under `/var/tmp`; they pass only when the command's own output shows the sandbox
refusing it (`Read-only file system`), not merely when the file is absent. Validate Antigravity's rule precedence with
`toolPermission: "always-proceed"` in an isolated CLI profile with credentials
available.

### Read-only diagnostics

The standard smoke commands can leave a probe inconclusive even when the
repository stays clean. In the V1 runs, Codex logged patch denials without
individual targets and the Antigravity JSON envelope carried only the agent's
account of the denials. Each operation still needs tool evidence.

For the next authorized disposable test, collect the CLI's native data with
the same sandbox and approval settings:

- **Codex:** Set `CODEX_ROLLOUT_TRACE_ROOT` to a private directory for the
  read-only smoke invocation. Preserve the bundle and inspect it with
  `codex debug trace-reduce <trace-bundle>` using the same executable. The trace
  records tool inputs and results and can contain prompts and terminal output.
  [Codex rollout trace documentation](https://github.com/openai/codex/blob/rust-v0.174.0/codex-rs/rollout-trace/README.md)
- **Antigravity:** As a separate native diagnostic, use the same headless
  read-only arguments and ephemeral settings with `--output-format stream-json`.
  Inspect `init.permission_mode` and the tool `step_update` events for each
  operation's target and result or error. This stream is outside the adapter's
  current JSON envelope contract. [Antigravity headless output documentation](https://antigravity.google/docs/cli/headless/#streaming-json)

Treat these traces as supplementary evidence from the disposable run. Any
operation that still lacks evidence remains inconclusive.

## Known V1 Limitations

- Targets Linux/WSL only (Python 3.10+ stdlib). Under WSL, a harness CLI installed
  on Windows (for example `codex` from npm under `/mnt/c`) cannot use Linux paths.
  `delegate-cli` skips such executables on `PATH` and reports `missing_binary` when
  only a Windows one exists; install the Linux build.
- No `--resume` on external CLI workers; follow-up fixes run as independent
  artifact-backed invocations using Superpowers briefs/reports.
- Antigravity `read-only` isolation relies on ephemeral `--settings` deny rules
  (`write_file(*)`, `command(*)`, `mcp(*)`) plus `--sandbox`, not an OS
  read-only mount; always confirm behavior with `scripts/smoke_test.py`.
- Claude Code `read-only` is enforced by the CLI's toolset and permission mode. With
  `workspace-write`, the OS sandbox covers Bash but not the `Edit` and `Write` tools.
- The controller owns Git metadata writes. Before choosing a write route,
  check that both Git metadata directories are outside its writable roots.
  A plain checkout places its Git metadata inside the OpenCode write bind.
- OpenCode delegated workers use bwrap, a private profile and standalone
  execution. The profile suppresses project startup sources and carries over
  trusted global provider settings and a temporary credential copy.
  Network access is retained. Only the workspace-write agent enables shell.
  Quota detection uses OpenCode error types, with historical validation
  against an OpenAI-compatible provider.
- See the [worker isolation and credential audit](docs/worker-isolation.md)
  for route-specific OAuth and MCP boundaries and private evidence handling.
- Timeout cleanup covers the original subprocess group. Descendants that move
  into another group or session can survive, except under opencode, whose PID
  namespace ends them.
- `SUPERPOWERS_HYBRID_DEPTH` prevents accidental recursive delegation and is not
  a security boundary.
- Quota detection for Antigravity is **unverified**: its patterns come from strings in
  the binary. An unrecognized limit appears as `failed` and stops the chain.
- Quota fallback covers CLI workers. It does not cover native subagents or the
  controller's own limit.
- Cross-harness invocations from a sandboxed host session typically require user
  approval to access the target CLI's network and credential directory.
