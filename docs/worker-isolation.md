# Worker isolation and credential handling

This audit covers Hybrid's four CLI worker routes at the SH-02 baseline
`3550662`. Effective permissions depend on the installed harness version,
the caller's sandbox, and the approved paths. Verify these for the selected
route before dispatch. Native subagents inherit controller-specific controls.
See the [native route guidance](../skills/superpowers-hybrid/references/routing-and-gates.md)
and [CLI contract](../skills/superpowers-hybrid/references/cli-contract.md).

| Harness | Filesystem and tools | Authentication and startup |
| --- | --- | --- |
| Codex | The adapter passes the requested `-s` mode to `codex exec`. The native sandbox governs commands. Verify protected paths and other tools for the effective profile. | The adapter uses native authentication and supplies no explicit MCP or settings-source override. Ephemeral execution concerns session persistence. Check MCP exposure separately. |
| Claude Code | Read-only limits the CLI to Read, Grep and Glob in dontAsk mode. Workspace-write requires a strict native Bash sandbox. Edit and Write use the CLI permission mode. | The adapter disables setting sources and supplies strict MCP configuration. Historical testing confirmed native OAuth still worked. Verify effective startup behavior on the installed version. |
| Antigravity | Read-only requests native sandboxing and denies write, command and MCP tools. Workspace-write relies on the native terminal sandbox. | Native authentication stays in use. The workspace-write settings contain no explicit MCP deny. The read-only tool rule alone does not establish startup isolation. |
| OpenCode | The adapter runs standalone inside bwrap with a read-only host filesystem, writable temporary profile and private PID namespace. Read-only omits shell and edit. Workspace-write adds shell and writable binds for the working directory and approved extra directories. | The private profile disables project config and filters global config to provider settings. Historical testing verified startup isolation for the tested plugin and MCP sources. Provider packages remain trusted input. The profile copies credential tables and discards OAuth refresh changes when the run ends. |

## Git metadata

The controller owns project Git writes. A plain checkout stores its Git
metadata under the working directory, where it is inside the OpenCode
workspace-write bind. A linked worktree keeps the per-worktree and common Git
directories elsewhere. Verify both paths and every approved writable root,
including extra directories. A linked worktree helps only when the effective
sandbox keeps those directories outside its writable roots. For Codex,
Claude Code and Antigravity, confirm the native sandbox's effective policy
for the selected route.

Delegate Chain checks HEAD and working-tree status before a quota-driven
follow-on writer. Its check does not establish pre-dispatch isolation or
prove that Git metadata stayed unchanged.

## Credentials, network and evidence

- The adapters inherit the caller's environment with route-specific
  adjustments. Keep unrelated secrets out of the worker environment. Use
  scoped authentication and treat the selected harness, profile and provider
  configuration as trusted inputs.
- A read-only mount restricts writes. It leaves mounted data readable at the
  filesystem layer. OpenCode retains network access in both modes. Only the
  generated workspace-write agent enables shell. Tool policy, filesystem
  isolation and network access are separate controls.
- Delegate Chain uses native local identity sources for account-scoped
  cooldowns. The stored state uses a salted account digest, with no account
  identifier or token.
- Keep raw logs and responses in a private evidence directory. For Bash,
  create a fresh directory with `mktemp -d` and use `umask 077` for dispatch
  and artifact creation. Ordinary raw log creation follows the process umask.
  Restrict permissions on existing evidence separately. Use synthetic data
  for probes and publish only sanitized findings.

## Evidence and limits

SH-02 checked generated commands, native setting flags and OpenCode bind
topology with synthetic inputs. The adapter, chain, smoke fixture and skill
suites passed with one expected skip. The live evidence in
[Learnings](agent/LEARNINGS.md) is version-specific. In particular, the
administrative Antigravity lifecycle experiment does not qualify its worker
sandbox or MCP startup. The audit leaves current live OAuth and MCP behavior
unverified where route-specific evidence is unavailable. Changes to credential
inheritance, artifact creation or writable roots require compatibility review.
