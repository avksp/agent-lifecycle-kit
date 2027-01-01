# OpenCode adapter

The OpenCode projection packages shared lifecycle skills, root `opencode.json`,
an OpenCode JS adapter under `adapters/opencode/`, and a derived capability
manifest at `adapters/opencode/capabilities.manifest.json`.

OpenCode-specific code projects lifecycle planning, freeze, workflow, review and
final-audit commands while ALK core remains the source of their semantics.

OpenCode loads plugins and skills separately. For a new project installation,
follow `INSTALL_FOR_AGENTS.md` at the root of the ALK checkout. The
`adapter install-plan` copy preview covers only the skills. Put `skills/`
and `docs/` side by side under `.opencode/` so relative skill links resolve.
Place `adapters/opencode/plugins/agent-lifecycle-kit.js` in `.opencode/plugins/`
and its descriptor in `.opencode/adapter.descriptor.json`. For user-level
installation, preserve the same layout under `~/.config/opencode/`. Review
existing files before merging an update.

Validate the source projection before any live run:

```bash
agent-lifecycle adapter validate --descriptor adapters/opencode/adapter.descriptor.json --baseline conformance/core/adapter-baseline.v1.json
agent-lifecycle adapter inspect --descriptor adapters/opencode/adapter.descriptor.json --skip-host-commands
python tools/release/validate_adapter_conformance.py --baseline conformance/core/adapter-baseline.v1.json --host opencode --evidence <adapter-conformance-evidence.json>
```

OpenCode CLI `1.18.9` has passed safe local inspection for version/help
surfaces, headless JSON run mode, model selection, permission flag discovery,
export and stats command discovery. The redacted summary is
`docs/adapters/evidence/opencode-0.7.0.md`.

The current source tree is `VERIFIED` for OpenCode CLI `1.18.9` only. The
accepted live evidence was captured on 2026-07-29 with host-local model
binding, bounded subscription resource caps, live conformance through the host
receipt, live calibration, and an ALK lifecycle final proof. The redacted live
summary is
`docs/adapters/evidence/opencode-host-local-live-2026-07-29.md`.

The verified scope covers OpenCode CLI `1.18.9`, the tested host-local model
binding and the evidence summary above.

## Launch through a verified local profile

OpenCode `1.18.15` has a separate version-bound local launch profile. Generate
and preflight it before a frozen `start --launch` call. The profile uses the
approved process arguments; the full adapter evidence range remains `1.18.9`,
and token accounting is `FIXTURE_ONLY`. See [Frozen-task launch through a verified
profile](../reference/qualified-host-launch.md).

The planning-only route has status `PLANNING_ONLY_UNSUPPORTED`; its
qualification path uses a safe native planning profile and live containment
evidence. See [Planning-only adapter
launch](../reference/planning-only-launch.md).

## Lifecycle-control status

For OpenCode, every operation in the descriptor (`install`, `discover`, `validate-envelope`, `launch`, `model-route-execution`, `wait`, `cancel`, `resume`, `tool-execution`, `adapter-event-stream`, `result-collection`, `usage-attestation`, `task-audit`, `final-audit`) publishes
`declaredLevel: GUIDANCE_ONLY`, `supportedLevel: GUIDANCE_ONLY`,
`qualifiedLevel: GUIDANCE_ONLY` and `qualificationStatus: NO_RECOMMENDATION`.
The managed-launch status is `WRAPPER_ONLY`. These are operation-level
lifecycle-control claims and are separate from the general adapter support
level in the matrix.

The page and the adapter skill describe how to follow ALK inside the host. They
do not claim that a prompt, plugin or wrapper blocks an action. An exact-version
host-owned producer may be qualified later for selected operations; offline
fixtures alone do not promote the level. See [optional adapter lifecycle
control](lifecycle-control.md) and [using ALK with an adapter](usage-modes.md).

## Use ALK with OpenCode

After copying the shared skills and JS projection into the configured OpenCode
directories, restart the host and ask: `Use the agent-workflow-orchestrator
skill for this task: <task>`. OpenCode owns the selected provider, model and
tools.

```text
Use the agent-workflow-orchestrator skill for this task.
Follow the full ALK lifecycle through reviewed planning, plan freeze,
implementation audits and accepted final proof.
Task: <describe the task or name the Markdown file to read>
```

For the command route:

```bash
agent-lifecycle start --adapter opencode --file task.md
```

The command creates ALK intake. For host execution, use the launch route through
a verified profile. See [Using ALK with an adapter](usage-modes.md).

## OpenCode 1.x and 2.x (2.18)

The descriptor's `maturity` and `liveTestedHostRange` preserve the historical
1.18.9 evidence and its source revision. They do not qualify the installed CLI.
Inspection reports `effectiveVersionQualification` separately: recognized stable
1.x/2.x with matching command discovery is `COMPATIBLE_UNVERIFIED`; unknown majors,
ambiguous versions, suffixes and wrong-family help are `UNSUPPORTED`. `VERIFIED`
requires accepted live evidence bound to the same version range, ALK source and
operation. CLI/help fixtures cannot supply that evidence. The exact-version
managed launch and its existing unsupported planning route remain separate.

For 1.x use `run MESSAGE --format=json --dir DIR --model provider/model
--variant VALUE`. For 2.x use `run MESSAGE --format=json --standalone
--model provider/model#variant` and set the subprocess working directory explicitly;
never pass removed `--dir` or `--variant` flags. Use repeated `--file=PATH`, a
unique `--title` and an explicit timeout. Approval flags require the existing
explicit model/tool authorization; discovery supplies no approval.

Discover export with `export --help` on 1.x and `session export --help` on 2.x.
The 2.x statistics surface includes `stats --json`. A zero exit status printing
root help is a refusal, not successful command discovery. No host installation
or global configuration is upgraded. Sources: [official CLI reference](https://opencode.ai/docs/cli/),
[1.19.3 run source](https://github.com/anomalyco/opencode/blob/e3c4eb242585dcd77be1a867391b7c25fd47ce52/packages/opencode/src/cli/cmd/run.ts)
and [2.0.32 run source](https://github.com/anomalyco/opencode/blob/843a6c514e606b436a7fe713422ace0a93ad3d61/packages/cli/src/commands/handlers/run.ts).

## Signing authority

Pin the expected signer fingerprint and an external trust root independently of
the supplied signing seed. Public trust documents can be world-readable; signing
keys must use owner-only POSIX permissions (0600 or 0400), checked on the actual
held file descriptor. Windows permission bits do not establish an ACL boundary.
Canonical/weak-point checks preserve the signed wire format. Fixed private-scalar
rounds reduce secret-dependent control flow; pure Python is not constant-time.
