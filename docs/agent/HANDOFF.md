# Handoff

Work: opencode as fourth harness, on branch `feat/opencode-support` (from `main` at
`2768458`).

- **Phase 0 (diagnosis):** done on 2026-12-18. Findings are in `LEARNINGS.md`
  ("opencode"). The fake-server harness used for it is not in the repo.
- **Decided:** `bwrap` around the whole worker in both modes (`DECISIONS.md`).
- **Phase 1 (opencode as controller):** done. Skill link, `hybrid-reader` agent and its
  installer link, skill and routing text, README. Offline tests pass. The global
  install ran on 2026-12-18; the real opencode lists `hybrid-reader` with its rules.
  A running `opencode serve --service` may need `opencode reload` to see new agents.
- **Phase 2 (`--harness opencode` worker):** done. `bwrap` sandbox, generated agent,
  event parser, effort as `#variant`, contract text. Offline tests pass, and the real
  CLI passed against the fake server: success, refusal, writes, escape blocked by
  `bwrap`, quota, rate limit, 5xx, timeout, effort.
- **Phase 3 (quota):** mostly done with phase 2. Detection and fixtures from the real
  CLI exist (`tests/fixtures/quota/opencode-*`). Missing: real provider errors other
  than the OpenAI-compatible fake.
- **Phase 4 (`delegate-chain`):** done. `provider:` and exact `model:` cooldowns for
  opencode, offline tests, and a real `--dry-run` with opencode candidates.
- **Phase 5 (smoke and docs):** done. `smoke_test.py --harness opencode` with offline
  tests; the live smoke with a free model passed in both modes (`LEARNINGS.md`).
- **Next:** a real hybrid session with opencode as controller (TUI activation with
  `@superpowers-hybrid` and a native `hybrid-reader` dispatch) and an opencode worker
  hitting a real provider limit, to replace the fake-server quota evidence.

Technical debt and limitations (opencode):

- `observed_model` is always `null` for opencode.
- The worker can write opencode's own state (credentials, session database) and has
  network access from `shell` in both modes.
- Quota and rate-limit classification comes from opencode and was verified only with
  an OpenAI-compatible fake. Anthropic, OpenCode Zen (`free-limit`, `go-limit`) and
  ChatGPT errors are unverified.
- The retry cut-offs (3 for rate limits, 6 for other errors) are constants.
- In a plain checkout `.git` is inside `--cwd`, so a `workspace-write` worker can run
  Git writes; only in a linked worktree is the Git directory read-only. This is the
  same for the other harnesses: the controller owns Git by instruction, not by sandbox.

Open points:

- Explicit activation in the opencode TUI is untested. In `run`, `@superpowers-hybrid`
  reaches the model as plain text and the model must load the skill itself.
- Native read-only relies on opencode's permission rules, and a project agent with the
  ID `hybrid-reader` would replace ours. The controller must check it at Gate 1.
- The agy quota error text is still unverified (carried over).
- The global links point into this checkout, so the installed skill and CLIs follow
  whatever branch is checked out here (carried over).
