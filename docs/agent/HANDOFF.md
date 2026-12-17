# Handoff

Work: Claude Code as third harness, then quota fallback (phases 0-5).
Branch: `feat/claude-and-quota-fallback`. One commit per phase, no push. Stop for
human approval after each phase.

- **Phase 0 (diagnosis):** done. Findings are in `LEARNINGS.md`.
- **Phase 1 (Claude as controller):** done. Decisions are in `DECISIONS.md`.
- **Phase 2 (`--harness claude` worker):** done, tested offline and with the real CLI
  against a fake loopback API. The live smoke test passed in both modes.
- **Phase 3 (`quota_exhausted`):** done, with fixtures captured from the real Claude
  and Codex CLIs on loopback. `delegate-cli` alone never falls back.
- **Phase 4 (`delegate-chain` and cooldown):** done, tested offline and with the real
  Claude and Codex CLIs on loopback.
- **Next:** Phase 5 (skill, references and README), awaiting approval. Until then the
  skill still forbids fallback and does not mention `delegate-chain`.

Open points:

- The agy quota error text is unverified.
- The skill text was not tested with live agents (paid calls need authorization).
- The global links were reinstalled on 2026-12-17 and follow this checkout's branch.
  `delegate-chain` is not linked yet; run `scripts/install.py install`.
