# Handoff

Work: Claude Code as third harness, then quota fallback (phases 0-5).
Branch: `feat/claude-and-quota-fallback`. One commit per phase, no push. Stop for
human approval after each phase.

- **Phase 0 (diagnosis):** done. Findings are in `LEARNINGS.md`.
- **Phase 1 (Claude as controller):** done. Decisions are in `DECISIONS.md`.
- **Next:** Phase 2 (`--harness claude` worker), awaiting approval.

Open points:

- The agy quota error text is unverified.
- `socat` was missing on 2026-12-17. The user will install it.
- The skill text was not tested with live agents (paid calls need authorization).
- The global `delegate-cli` and Codex skill symlinks point to a directory that no
  longer exists. `scripts/install.py install --force` is authorized once the user has seen
  the list of links.
