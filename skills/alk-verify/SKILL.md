---
name: alk-verify
description: Independently review an ALK task attempt, validate its evidence and distinguish typed audit from acceptance and finalization.
---
1. `agent-lifecycle workflow status --state "$STATE"` reads the current run.
   Bind STATE, MANIFEST and LOCK to its canonical files. Confirm the task ID,
   attempt, source revision and result match the TASK_AUDIT packet.
2. `agent-lifecycle plan check --manifest "$MANIFEST" --lock "$LOCK"`
   Check the diff, ownership, tests and evidence against every frozen criterion.
   Reuse evidence only for identical inputs and scope. Require full review for
   uncertain locality, architecture or trust changes. Record missing proof.
3. Require independent semantic review before typed audit. Reject self-review.
   Bind TASK, RESULT and REVIEW to the task ID and original artifacts.
   Choose a fresh AUDIT output path. Include required evidence and sandbox
   receipts with --evidence and --sandbox-receipt. Add --review-mesh-quorum
   when required by the frozen plan. Missing required proof blocks acceptance.
4. `agent-lifecycle audit implementation --manifest "$MANIFEST" --state "$STATE" --task "$TASK" --result "$RESULT" --review "$REVIEW" --out "$AUDIT"`
   Inspect status, verdict and findings. Preserve failed attempts. Return
   mandatory findings for authorized remediation with their IDs and evidence.
5. A typed PASS alone cannot accept a task. Verify native acceptance separately.
   After all required tasks are accepted, require independent final audit and
   native finalization. Keep CI, merge and publication separately authorized.

## Limits

Continue authorized steps without routine confirmation. Respect stricter limits.
Stop for a decision when authority or budget runs out, two review rounds leave
mandatory findings open, criteria or contract must change, or the same command
fails twice for the same reason. Warn on estimate overruns and retain valid results.
Preserve all attempts, elapsed time and cached input. Missing usage stays unknown.
Never raise limits without approval.
