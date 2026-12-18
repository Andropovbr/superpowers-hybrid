# Quota fixtures

- `claude-*` and `codex-*`: real output of Claude Code 2.1.351 and codex-cli 0.178.0
  against a fake loopback API on 2026-12-17 (local zone America/Sao_Paulo). Session
  fields and paths were removed.
- `agy-unverified-*`: written by hand from strings found in the agy 1.5.31 binary.
  Replace them when a real quota failure is captured.
- `opencode-*`: real `--format json` output of opencode 2.6.4 against a fake
  OpenAI-compatible server on loopback on 2026-12-18: `insufficient_quota` 429
  (`quota`), 402 (`payment`), and 429 with `retry-after: 1` cut at the third attempt by
  `delegate-cli` (`rate`). Session, message, part and snapshot IDs were replaced.
