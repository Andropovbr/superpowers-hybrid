# Persistent project knowledge

Before investigating a problem, consult the relevant
entries in docs/agent/LEARNINGS.md and DECISIONS.md.

At the end of each significant task:

- Record new, verified technical discoveries.
- Document failed approaches worth avoiding.
- Preserve relevant architectural decisions.
- Reference source files and supporting evidence.
- Update existing entries instead of duplicating them.
- Remove obsolete or superseded information.

Keep entries concise and actionable.
Do not record routine actions or speculative conclusions.

Before ending an incomplete session, update HANDOFF.md
with the current state, blockers and next steps.

Verify recorded knowledge against the current code
when correctness depends on it.

## Development principles

- Consult ROADMAP.md and approved issue scope before starting work.
- Prefer deterministic code to inference for infrastructure operations.
- Preserve human approval gates, approved routing and fallback boundaries.
- Keep upstream Superpowers and its canonical ledger compatible and unchanged by Hybrid-specific state.
- Keep stable installations isolated from development worktrees.
- Prefer existing evidence, offline tests and measured improvements over speculative optimization.
- Obtain explicit approval before paid validation or scope expansion.
- Keep usage and quota data local by default; distinguish provider accounting and unknown values.
- Verify isolation boundaries; use supported interfaces and never expose credentials.
- Optional features must not block core execution; document blockers and limitations.
