# Handoff

Updated: 2026-12-29.

## Current work

SH-01, GitHub issue #2: isolate stable installation from development worktrees.

- Branch: `feat/sh-01-stable-installation`.
- Historical base: `4dc69821d238895e5cf1ccc024066618b6b6bb25`.
- Approved implementation checkpoint:
  `45257dd8328770b182bc946c645cb3c0382bdc4e`.
- The implementation checkpoint is published on GitHub.
- Main remains unchanged by SH-01.
- OpenCode support was merged previously; all four harnesses remain supported.
- This branch is development work, not an approved global installation.

## Completed stages

- A: committed, versioned release materialization and verification.
- B: stable current pointer, six managed links and legacy migration.
- C: installation state, upgrade, rollback, journal and explicit recovery.
- D.1: Antigravity source and historical contract investigation.
- D.2: approved synchronization architecture.
- D.3: isolated Antigravity CLI 1.6.0 experiments, 9/9 accepted.

Stage C technical assessment: 97/100.
Last approved validation: 244 installer tests and 394 regression tests passed.
These are historical results, not a fresh run at documentation publication.

See `DECISIONS.md` for approved policy and `SH-01-ANTIGRAVITY.md`
for experimental evidence, limitations and proposed implementation contracts.

## Next steps

D.4.1 through D.4.3 published at debf19a. D.4.4.1 accepted after
runs 33, 34, 37 and 38. Owner authorized controller review after the run
38 external read denial. No retry or additional access was required.
Independent offline regression passed (389 installer, 543 full including
one expected skip, zero sentinel invocations). See external SH-01 run 38
independent-validation/ and the scoped lifecycle commit containing this entry.

D.4.4.2 and D.4.5 accepted offline after runs 40 and 41. F7 fixed.
See SH-01/41-uninstall-f7/independent-validation/ for the fault probes,
end-to-end lifecycle and regressions (405 installer, 559 full including
one expected skip, zero sentinel calls). The commit containing this entry
is the uninstall checkpoint.

D.5 accepted on 0db3c88. Native Antigravity completed the full isolated
lifecycle in run 43. See external SH-01/43-real-isolated-qualification/
results/qualification.md and qualification.sha256.
E accepted after run 44 and controller correction F8. Offline regression
passed (406 installer, 560 full including one expected skip). The code
and tests match run 44. Run 45 validates the corrected README commands
in a disposable checkout and HOME with Antigravity skipped and Git
blocked outside the checkout. See external SH-01/45-final-acceptance/.

All three issue #2 acceptance criteria verified. The consolidation commit
containing this entry is the final checkpoint. Merge, issue closure and
global migration each remain subject to owner authorization.

## Important blockers and limitations

- Keep SH_RUN_AGY_INTEGRATION=0 for offline regression.
- Local journal recovery covers upgrade and rollback only.
- Serial lifecycle operations are assumed; concurrent safety is not established.
- No proven power-loss durability or whole-installation atomicity.
- Real synchronization of the complete Hybrid plugin is not yet verified.
- Stage C ended with 6,044 installer lines and 12,719 installer-test lines.
  Complexity and maintainability require explicit review during D.4 and E.
- Do not remove meaningful coverage merely to reduce line counts.

## Resume on another machine

Fetch the published feature branch and inspect its current HEAD.
The documentation commit may be newer than the implementation checkpoint.

Use a separate development worktree where practical. Do not install this
development branch globally.

Before dispatch:

- Verify the intended branch, exact current base and worktree cleanliness.
- Replace old dirty-worktree checkpoint gates with checks against the new
  committed baseline.
- Verify available native harness binaries, routing and sandbox capabilities.
- Obtain approval for the selected model, effort, timeout and fallback policy.
- Keep agent output and raw evidence outside the repository.
- Do not launch paid validation or modify global installations without approval.

The previous development gates expected uncommitted changes relative to
4dc6982. They must not be reused unchanged after the checkpoint publication.

## Private evidence

Raw delegation logs, patches, experimental fixtures and incremental learning
records are maintained outside the repository under:

`superpowers-hybrid-runs/SH-01/`

A private compressed backup was created at the implementation checkpoint,
with a SHA-256 sidecar. Transfer both files privately to another machine.

The backup includes the D.3 consolidation and original failed acceptance gates.
Do not publish raw evidence, credentials or machine-specific configuration.

Some evidence manifests contain absolute paths. Verify the original archive
before adapting paths, and preserve original evidence unchanged.

Sandbox acceptance was machine-specific. Revalidate isolation before any
real external experiment on another machine.

## Previous OpenCode integration

The fourth-harness implementation was merged before SH-01.
Historical implementation details and verified behavior remain in
`DECISIONS.md` and `LEARNINGS.md`.

The following outstanding limitations are retained from the earlier handoff.

Technical debt and limitations (opencode):

- `observed_model` is always `null` for opencode.
- The worker has network access from `shell` in both modes.
- Tokens refreshed during a worker run stay in the discarded profile. A provider that
  rotates refresh tokens could then need a new login. Untested with a real OAuth
  provider; no provider is logged in on this machine.
- The worker's `shell` sees `XDG_*` pointing into the temporary profile, so tools
  that keep config under `XDG_CONFIG_HOME` (for example `git`'s
  `~/.config/git/config`) do not see the user's files there.
- Each run copies opencode's database (SQLite backup, then emptied). A very large
  session history makes that copy slower.
- Quota and rate-limit classification comes from opencode and was verified only with
  an OpenAI-compatible fake. Anthropic, OpenCode Zen (`free-limit`, `go-limit`) and
  ChatGPT errors are unverified.
- The retry cut-offs (3 for rate limits, 6 for other errors) are constants.
- Under WSL, `delegate-cli` skips Windows executables (on drvfs mounts) and reports
  `missing_binary` when only one exists. This machine has only the Windows `codex`, so
  Codex workers cannot run here until the Linux build is installed.
- In a plain checkout `.git` is inside `--cwd`, so a `workspace-write` worker can run
  Git writes; only in a linked worktree is the Git directory read-only. This is the
  same for the other harnesses: the controller owns Git by instruction, not by sandbox.

Open points:

- Explicit activation in the opencode TUI is untested. In `run`, `@superpowers-hybrid`
  reaches the model as plain text; in the end-to-end test the model loaded the skill.
- Test leftovers: the `wordstats` project in the session scratchpad and its worktree
  under `~/.local/share/opencode/worktree/abe7c6/`. Superpowers is cloned in
  `~/.local/share/superpowers`.
- Native read-only relies on opencode's permission rules, and a project agent with the
  ID `hybrid-reader` would replace ours. The controller must check it at Gate 1.
- The agy quota error text is still unverified (carried over).
- The existing global installation still points into the original checkout.
  SH-01 implements isolation in the development branch, but global migration
  has not been authorized or performed.
