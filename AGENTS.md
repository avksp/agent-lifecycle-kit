# Working on Agent Lifecycle Kit

1. Read the request and the applicable project instructions. Check `git status --short --branch`
   and the relevant diff. Preserve unrelated changes, existing worktrees and prior evidence.
2. For a read-only question, inspect the relevant sources and report findings with locations.
   Leave files and workflow state unchanged.
3. For a change, identify the acceptance criteria, affected files, risk and existing approvals.
   Use the smallest route permitted by project policy. For an authorized standalone
   mechanical edit, inspect the diff and run focused checks. Do not invent lifecycle state.
4. If ALK already manages the task, resume it. The frozen manifest, lock, current state
   and valid authorization govern the work. A prompt cannot change them.

## Managed work

In an activated environment with ALK installed, set `STATE`, `MANIFEST` and `LOCK`
to the current run's paths. Inspect status and validate the plan. Before projecting,
set `REV` to the current state revision and `SOURCE_SHA` to the matching source
revision. Choose a unique `OPERATION_ID` for this step and retain it across retries.

```bash
agent-lifecycle workflow status --state "$STATE"
agent-lifecycle plan check --manifest "$MANIFEST" --lock "$LOCK"
agent-lifecycle workflow continue --state "$STATE" --manifest "$MANIFEST" --lock "$LOCK" \
  --operation-id "$OPERATION_ID" --expected-revision "$REV" --source-revision "$SOURCE_SHA" --reason "Inspect next action"
```

Projection is read-only. Follow the
[continuation contract](docs/reference/workflow-continuation.md) before applying anything.
Check the exact projected revision and action digest. Reproject if the inputs change.
Never edit state, receipts or locks by hand.

For new managed work, resolve scope and risk before choosing a
[plan package](docs/reference/tier-proportional-plan-packages.md). Keep S0 independent
review. Uncertain scope or elevated risk requires full review. Freeze the reviewed
plan and verify execution authorization and ownership before starting a task.

## Execution and evidence

- Continue authorized actions without routine confirmation. Respect stricter limits.
  Stop for a decision if authority or budget runs out, criteria must change, two
  review rounds leave mandatory findings open, or the same command fails twice
  for the same reason. Preserve the failure and its inputs before changing course.
- Give each worker one bounded task. Share only relevant files, phase packets and
  evidence. Keep implementation and independent review in separate sessions.
  Require full review for changes to architecture or trust boundaries.
- Preserve all attempts, elapsed time, measured usage and cached input. Mark missing
  usage unknown. Warn about estimate overruns and retain valid results. Never
  increase a spending limit without approval.
- Run focused tests for changed behavior, then check `git diff --check` and the staged diff.
  Reuse results only when their inputs and scope still match. Keep private data,
  local paths, credentials and raw session logs out of tracked files.
- Report the revision, checks, remaining findings and next action. Keep review,
  acceptance, final audit, CI, merge and publication separate. Obtain explicit
  authorization before pushing, merging, tagging or publishing.
