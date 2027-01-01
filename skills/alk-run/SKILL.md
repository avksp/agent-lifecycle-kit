---
name: alk-run
description: Resume an authorized ALK workflow from durable state, project its next action and execute one bounded task at a time.
---
1. `agent-lifecycle workflow status --state "$STATE"` reads the current run.
   Bind STATE, MANIFEST and LOCK to the existing run files before use.
   Check ownership, execution mode, approval, remaining limits and task dependencies.
   Keep S0 independent review. Plan-only mode grants no execution rights.
   Never push, merge or publish without separate approval.
2. `agent-lifecycle plan check --manifest "$MANIFEST" --lock "$LOCK"`
   This checks the lock envelope. For package integrity on disk, run
   `agent-lifecycle plan verify --manifest "$MANIFEST" --lock "$LOCK"`
   from the repository root. Require a passing report and
   `checks.lock.result.filesystemVerified=true` before claiming file verification.
   Require matching frozen inputs. Set REV to the current state revision,
   SOURCE_SHA to the matching source commit and OPERATION_ID to a unique
   identifier for this action. Keep it across retries of that action.
3. `agent-lifecycle workflow continue --state "$STATE" --manifest "$MANIFEST" --lock "$LOCK" --operation-id "$OPERATION_ID" --expected-revision "$REV" --source-revision "$SOURCE_SHA" --reason "Resume authorized work"`
   Projection is read-only. For INPUT_REQUIRED or WAITING, check the named
   dependency and collect requiredInputs within authority. Project again with
   those inputs when available. For task-result, include --result and requested receipts.
   For BLOCKED, preserve the reason and resolve it before advancing.
4. For READY, verify the exact authorized action. Repeat the projection command
   with identical inputs and add `--apply --projected-state-revision "$PROJECTED_REV" --projected-action-digest "$DIGEST"`
   using action.stateRevision and action.actionDigest. Reproject after any change.
   Verify APPLIED and one revision advance. Never edit state or locks manually.
5. Dispatch only after APPLIED for action.route task-start and its action.taskId.
   Start only the selected frozen task. Supply IMPLEMENTATION with its paths,
   criteria and checks to one worker. Record the result and send TASK_AUDIT
   to an independent reviewer. For authorized retries, send REMEDIATION with
   open finding IDs and the delta.
6. For every other transition, do not launch a worker. Recheck status and
   blockers after each transition. If work remains, project the next action
   with the current revision and a fresh operation ID.

## Limits

Continue authorized steps without routine confirmation. Respect stricter limits.
Stop for a decision when authority or budget runs out, two review rounds leave
mandatory findings open, criteria or contract must change, or the same command
fails twice for the same reason. Warn on estimate overruns and retain valid results.
Preserve all attempts, elapsed time and cached input. Missing usage stays unknown.
Never raise limits without approval.
