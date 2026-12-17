# Handoff

Work: Claude Code as third harness, then quota fallback (phases 0-5).
Branch: `feat/claude-and-quota-fallback`. One commit per phase, no push. Stop for
human approval after each phase.

- **Phase 0 (diagnosis):** done. Findings are in `LEARNINGS.md`.
- **Phase 1 (Claude as controller):** done. Decisions are in `DECISIONS.md`.
- **Phase 2 (`--harness claude` worker):** done, tested offline and with the real CLI
  against a fake loopback API.
- **Next:** Phase 3 (`quota_exhausted`), awaiting approval.

Open points:

- The agy quota error text is unverified.
- `socat` was missing on 2026-12-17. The user will install it.
- The skill text was not tested with live agents (paid calls need authorization).
- The live Claude smoke test has not run. It needs `socat` and authorization for paid
  calls.
- The global links were reinstalled on 2026-12-17 and follow this checkout's branch.
