# SH-01.D.3 — Antigravity experimental findings

## Scope

Antigravity CLI 1.6.0.
Disposable HOME and approved Bubblewrap V2 isolation.
Synthetic minimal plugins and synthetic persistent data.
No model invocation or personal plugin operations.

## Results

| Experiment | Result |
|---|---|
| EXP01 | Offline administrative commands verified |
| EXP02 | Initial installation verified |
| EXP03 | Independent installed content verified |
| EXP04 | Functional idempotence verified |
| EXP05 | Same-version direct replacement verified |
| EXP06 | Synthetic persistence baseline verified |
| EXP07 | Direct rollback and persistence verified |
| EXP08 | Malformed JSON rejection with state preserved |
| EXP09 | Uninstall and persistence verified; complementary acceptance |

## Established observations

- Administrative commands tested work without network access.
- Plugin help can create administrative directories.
- Stderr output alone does not establish failure.
- Installed fixture files are independent copies.
- Reinstallation can update importedAt without changing functional content.
- Direct installation replaces an existing same-name, same-version plugin.
- Different installed contents can produce byte-identical plugin listings.
- Direct replacement supports the tested A -> B -> A cycle.
- Synthetic persistent data survived B -> A replacement.
- Malformed plugin.json was rejected with exit code 1.
- All observed persistent state survived that rejection.
- Uninstall removed the installed plugin and its administrative record.
- Uninstall preserved the synthetic persistent data.
- The final import_manifest.json represented empty imports as null.

## Acceptance corrections

EXP04 original gate rejected an importedAt-only change.
EXP05 continuation verified the exact administrative difference.

EXP09 original gate rejected imports:null.
Complementary static acceptance verified that representation alongside
empty listing, absent installed content and preserved persistent data.

Original failed gates and evidence remain unchanged.
Neither operation was repeated to obtain a passing result.

## Limitations

- Minimal fixtures are not the complete Superpowers Hybrid plugin.
- Only the tested Antigravity version is covered.
- Snapshots do not establish absence of intermediate writes.
- Replacement and uninstall atomicity are not established.
- Abrupt process termination and power loss were not tested.
- Failure preservation is established only for malformed JSON.
- Persistence findings concern the synthetic directory and file tested.
- Disabled plugin replacement semantics were not tested.
- Other plugin sources and custom layouts were not tested.
- Isolation is not a general hostile-code security certification.
- No claim of universal compatibility is made.

## Evidence provenance

The investigation used 16 real administrative CLI invocations,
without model calls or agent delegations during D.3.

All nine experiments were accepted. Original EXP04 and EXP09
negative gates remain preserved with complementary acceptance evidence.

The accepted implementation checkpoint is `45257dd`.
Raw evidence is stored privately outside the repository under
`superpowers-hybrid-runs/SH-01/`.

The following isolation acceptance is historical. It does not authorize
new execution or establish isolation on another machine.

---

# SH-01.D.3.1 — Isolation acceptance

Sandbox: V2
Scope: controlled Antigravity plugin lifecycle experiment.

Accepted evidence:
- Private user, mount, PID, network, IPC and UTS namespaces.
- Disposable HOME and restricted environment.
- PWD explicitly validated.
- Zero observed process capabilities.
- NoNewPrivs enabled.
- No external network interfaces or usable external routes.
- No terminal attached to standard descriptors.
- Protected executable and fixture mounts.
- Host sentinel inaccessible.
- Effective masking of tested WSL-specific mount paths.

The original V2 probe reported three failures because
underlying mounts remained registered in mountinfo.

The complementary visibility probe demonstrated that
the registered underlying paths were inaccessible.

Original negative results remain preserved.

Limitations:
- No seccomp filter.
- Shared host kernel.
- Selected isolation properties tested, not a complete
  security certification.
- Approval restricted to the planned experiment.

Antigravity execution is not authorized by this record.
Separate explicit authorization remains required.

---

# SH-01.D.4 — Proposed implementation contracts

These contracts combine approved D.2 decisions with D.3 observations.
Implementation and additional policy decisions require separate approval.

## Local lifecycle boundary

- Preserve the approved Stage C local lifecycle.
- Preserve transaction.json and state.json contracts.
- Complete and verify local operations before external synchronization.
- External synchronization failure must be reported explicitly.
- Preserve the completed local release on external failure.
- Do not automatically roll back or retry.
- recover remains exclusively local.

## Shared Antigravity synchronization

- Use a validated immutable release as the installation source.
- Never use the mutable development checkout as installation source.
- Share synchronization logic across install, upgrade, rollback
  and sync-agy.
- Use supported Antigravity administrative commands.
- Do not uninstall before replacement.
- Verify installed state after successful installation.
- Do not treat exit code zero as proof of synchronized content.

## Observation and identity

- Inspect plugin list --json using a bounded subprocess.
- Validate the relevant plugin identity and enabled state.
- Verify relevant installed content against the selected release.
- Name, version and listing equality alone are insufficient.
- Validate filesystem paths before inspecting installed files.
- Do not follow unexpected symlinks or trust arbitrary listed paths.
- Missing, ambiguous or unreadable evidence must not be reported
  as synchronized.
- Do not introduce redundant persistent synchronization state.

## Proposed observation states

- synchronized
- out_of_sync
- not_installed
- disabled
- unavailable
- unverified
- error
- skipped_by_flag

Exact JSON schema and exit code mapping remain to be finalized.

## No-op behavior

When identity, enabled state and relevant content are verified,
avoid unnecessary reinstallation.

A disabled plugin requires an explicit policy decision.
Do not silently enable it based on the fixture experiments.

## Uninstall

- Use the supported plugin uninstall command.
- Verify effective absence after the command.
- Do not manually delete plugin data.
- Preserve Hybrid releases and user configuration as previously agreed.
- Do not claim universal preservation of Antigravity data.
- Report external uninstall failure separately from local completion.

## Compatibility

- Preserve --skip-agy-plugin and the existing --skip-agy alias.
- Preserve explicit HOME and environment handling contracts.
- Preserve existing supported harnesses and local lifecycle gates.
- Dry-run must not launch Antigravity.
- sync-agy must respect the pending transaction guard.
- sync-agy must not mutate local lifecycle artifacts.

## Testing

- Default regression must not invoke real Antigravity.
- Real integration validation requires explicit opt-in.
- Use deterministic fakes for administrative subprocess contracts.
- Include missing executable, timeout, nonzero exit and malformed JSON.
- Include identical listing with different installed content.
- Include successful installation with failed content verification.
- Include external failure after successful local lifecycle completion.
- Include skipped, disabled, unavailable and unverified states.
- Test no-op behavior and absence of unintended retries.
- Preserve existing Stage C regression coverage.

## Complexity constraints

- Prefer shared helpers over duplicated lifecycle implementations.
- Do not reproduce Antigravity's internal administrative machinery.
- Do not depend on import_manifest.json as the primary identity source.
- Do not add dependencies without approval.
- Keep Stage E simplification as an explicit acceptance requirement.

---

# Decisions remaining before D.4 implementation

1. Define the relevant installed-content projection for the complete
   Superpowers Hybrid plugin.

2. Determine how to validate the reported installed path without
   trusting arbitrary paths or hardcoding an unsupported layout.

3. Define behavior when the plugin is disabled.

4. Define behavior when the Antigravity executable is unavailable.

5. Define when unverified observations must block synchronization
   rather than trigger replacement.

6. Finalize subprocess timeout, JSON result schema and exit codes.

7. Define uninstall verification when the plugin was already absent.

8. Separate default offline regression from opt-in real integration.

9. Preserve compatibility with existing installer flags and callers.

10. Establish a complexity budget for D.4 and subsequent Stage E.

## Residual risks

- No external transaction atomicity.
- No crash or power-loss guarantee for Antigravity operations.
- Unknown behavior for installation failures after mutation begins.
- Unknown disabled-plugin replacement behavior.
- Minimal fixtures may differ from the complete plugin layout.
- Administrative schemas may vary across Antigravity versions.
- Local and external lifecycle states can temporarily diverge.
- Installer and test suite size remain significant technical debt.

## Remaining implementation decisions

The following recommendations have been proposed but not yet approved:

- D-07: compare the manifest and relevant distributed plugin files.
- D-08: validate installed paths against a trusted root.
- D-09: respect disabled state; do not silently enable the plugin.
- D-10: preserve local completion when Antigravity is unavailable.
- D-11: block automatic replacement when identity is unverified.
- D-12: initially use a 30-second administrative command timeout.
- D-13: treat verified absence during uninstall as idempotent success.
- D-14: use explicit environment opt-in for real integration tests.
- D-15: preserve existing flags, environment and caller compatibility.
- D-16: share helpers and avoid duplicating lifecycle implementations.

The complete content projection, exact status schema, exit-code mapping
and implementation details remain open.

Do not implement these proposals without human approval.
