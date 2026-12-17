# Handoff

Work: Claude Code as third harness, then quota fallback (phases 0-5).
Branch: `feat/claude-and-quota-fallback`. One commit per phase, no push. Stop for
human approval after each phase.

- **Phase 0 (diagnosis):** done. Findings are in `LEARNINGS.md`.
- **Next:** Phase 1 (Claude as controller), awaiting approval.

Open points:

- The agy quota error text is unverified.
- `socat` is not installed, so the Claude Bash sandbox cannot start.
- The global `delegate-cli` and Codex skill symlinks point to a directory that no
  longer exists. Reinstalling needs `scripts/install.py install --force`.
