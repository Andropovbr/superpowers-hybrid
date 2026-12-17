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
- **Phase 5 (skill, references and README):** done. All phases are complete.
- **End-to-end test (2026-12-17):** passed with a Claude controller and Codex, agy, and
  Claude workers on a small real project. Gates 1 and 2 stopped for the human. It exposed
  three gaps in the skill text, now fixed: no directory for steps before the plan,
  missing routing lines, and a review record left as `running`.
- **Next:** the user decides how to integrate the branch.

Open points:

- The agy quota error text is unverified.
- Not tested with live agents: the three text fixes above, the quota exception, Gate 3,
  and Codex or agy as controller (paid calls need authorization).
- The global links were reinstalled on 2026-12-17 and follow this checkout's branch.
