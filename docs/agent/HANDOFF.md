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
- **End-to-end (2026-12-18):** passed with an opencode controller on a free model,
  planning on Claude `haiku`, implementation on `haiku`, review on agy
  `gemini-4-neon-low` (`LEARNINGS.md`). It found two problems: the Windows `codex`
  binary cannot run from WSL, and Claude workers could not run commands with `$?`
  (fixed). Gates 1, 2 and 3 held, including two real Gate 3 stops.
- **Next:** decide how to handle a Windows `codex` on WSL; then push and open the PR.

Technical debt and limitations (opencode):

- `observed_model` is always `null` for opencode.
- The worker can write opencode's own state (credentials, session database) and has
  network access from `shell` in both modes.
- Quota and rate-limit classification comes from opencode and was verified only with
  an OpenAI-compatible fake. Anthropic, OpenCode Zen (`free-limit`, `go-limit`) and
  ChatGPT errors are unverified.
- The retry cut-offs (3 for rate limits, 6 for other errors) are constants.
- `delegate-cli` does not detect a Windows binary (for example `codex` from npm under
  `/mnt/c`) and launches it; it then fails on Linux paths. A check that reports
  `missing_binary` with a clear message would stop this before dispatch.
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
- The global links point into this checkout, so the installed skill and CLIs follow
  whatever branch is checked out here (carried over).
