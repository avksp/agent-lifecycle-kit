# Local host launch

Local host launch is an advanced, explicit way to start one external command
after ALK has accepted a fully bound frozen run. It keeps the adapter support
level and host credentials under their declared boundaries, and it does not
inject task text or turn a
`WRAPPER_ONLY` adapter into a publicly supported native launcher.

Release 1.78 performance changes do not relax this boundary: profile
validation is not cached, process limits and cleanup remain mandatory, and
performance evidence cannot grant launch authority. See [performance and
resource budgets](performance-and-resource-budgets.md).

The local profile is operator-owned and must be stored below
`.alk/host-launch/`. The complete `.alk/` tree is ignored by Git.
Its public schema id is `agent-local-host-launch-profile.v1`.

## Create a local profile

For Codex `0.147.0`, Claude Code `2.1.226` and OpenCode `1.18.15`, prefer the
shipped version-bound builder described in [Frozen-task launch through a verified
profile](qualified-host-launch.md). The manual format below remains available
for an operator-owned wrapper and does not carry a host qualification claim.

Create `.alk/host-launch/codex.json`:

```json
{
  "schemaVersion": "agent-local-host-launch-profile.v1",
  "status": "LOCAL_OPT_IN",
  "adapterId": "codex",
  "executable": "codex",
  "argvTemplate": [],
  "versionProbeArgs": ["--version"],
  "env": {
    "allow": ["HOME", "PATH"],
    "allowPatterns": [],
    "projectPolicyAllowed": false
  },
  "timeoutSeconds": 30,
  "shell": false,
  "writesNativeConfig": false,
  "promptInjectionDefault": false,
  "publicSupportClaimed": false,
  "productionPromotionClaimed": false
}
```

`executable` is one exact process token, not a command string. Shell
executables, relative path traversal, environment wildcards, partial
placeholder interpolation and unknown placeholders are rejected.

`versionProbeArgs` is restricted to exactly `--version`, `-V`, or `version`.
A bare executable name also requires `PATH` in the exact environment allowlist.
This keeps `preflight` a version probe instead of a general command runner.

`argvTemplate` accepts literal tokens and these whole-token placeholders:

- `{adapter_id}`;
- `{state_path}`, `{manifest_path}` and `{lock_path}`;
- `{task_id}`, `{operation_id}` and `{source_revision}`;
- `{risk_profile_digest}`.

Raw task text is deliberately absent. A profile can start an installed host or
wrapper, but it cannot smuggle an unreviewed prompt into argv.

## Inspect and preflight

Inspection validates the path, schema and digest without starting a process:

```bash
agent-lifecycle host-launch inspect \
  --profile .alk/host-launch/codex.json
```

Preflight checks the executable identity before starting a version probe.
If that check fails, ALK reports `processCalls: 0`. Otherwise it runs the
executable once with `versionProbeArgs` and a timeout of at most 10 seconds.

```bash
agent-lifecycle host-launch preflight \
  --profile .alk/host-launch/codex.json
```

After a probe, the receipt includes `processCalls: 1`, the profile digest,
exit status and redacted output. A timeout or nonzero probe exit fails preflight.

Check the CLI exit code and the top-level JSON `status`. Require exit code
`0` and `status` equal to `PASS` before treating preflight as successful.
The CLI can exit with `0` and report `FAIL` even when `probeReceipt.status`
is `PASS`. Read `blockers`. For `qualified-launch-version-mismatch`, compare
`actualVersion` and `expectedVersion`. Use a qualified CLI and profile pair
before retrying. A successful probe alone grants no permission to launch.

For a shipped verified profile, ALK records the qualification result in
`agent-host-launch-qualification-receipt.v1` after the probe. Managed launch
requires a passing receipt matching the profile digest and CLI version.

If ALK reports `qualified-launch-receipt-already-exists`, preserve the original
receipt. Run preflight in a separate clean checkout with the unchanged shipped
profile and the matching CLI. Editing `receiptFile` changes the profile digest.
Keep the new receipt in that checkout. It does not qualify the original one.

## Launch a frozen run

First produce a complete `agent-adapter-task-run-request.v1` whose `state`,
`manifest`, `lock`, `task`, `operationId`, `expectedRevision` and
`sourceRevision` identify one frozen ALK task. For S1/S2, provide a valid
host-local model profile so ALK can derive resource caps and usage requirements.

```bash
agent-lifecycle start \
  --adapter codex \
  --mode implement \
  --file work/my-run/adapter-run-request.json \
  --risk auto \
  --host-model-profile profiles/hosts/codex-live-profile.v1.json \
  --launch \
  --host-launch-profile .alk/host-launch/codex.json
```

Immediately before process creation ALK verifies the frozen manifest and lock,
workflow lineage, task identity, derived risk profile, profile adapter and
explicit `--launch` flag. Only `launch_from_local_profile` reaches the secure
process runner.

The foundation does not inject task text or attach to a previous native host
conversation. A host-specific wrapper may use the frozen identity placeholders
to find its own reviewed input. Public host-specific launch qualification is a
separate evidence step.

## Fail-closed boundaries

- `start` with raw text, Markdown, research, plan or review mode never launches.
- `--launch` and `--host-launch-profile` must be supplied together.
- `host-launch inspect` starts zero processes.
- `host-launch preflight` starts at most one bounded version probe.
- `adapter session start --launch` remains blocked.
- `launch_from_descriptor` remains blocked even for a custom `SUPPORTED`
  descriptor.
- Environment values are selected only by exact names and are never written to
  receipts.
- Process output, argv paths and startup errors use shared receipt redaction.

See [Managed adapter sessions](managed-adapter-sessions.md), [Risk-aware
execution](risk-aware-execution.md) and the [Adapter support
matrix](../adapters/support-matrix.md).
