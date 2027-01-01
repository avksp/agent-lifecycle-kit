---
name: alk-spec
description: Prepare or revise an ALK plan and hand it to an independent reviewer before freeze. Use for specifications, scope and acceptance criteria.
---
1. `agent-lifecycle plan package-profiles` shows the obligations for each tier.
   Inspect the request, current revision and existing plan first. Resume existing
   work without replacing its files. For a question alone, report findings and stop.
2. For an authorized new full S2 draft only, choose a new directory OUT, artifact
   root, author, owner and verified base ref and full commit SHA. Create the parent
   of OUT first. Set ARTIFACT_ROOT separately and bind the remaining variables.
   `agent-lifecycle plan scaffold --out "$OUT" --artifact-root "$ARTIFACT_ROOT" --author "$AUTHOR" --owner "$OWNER" --base-ref "$BASE_REF" --base-sha "$BASE_SHA"`
3. Fill the draft with measurable outcomes, exclusions, dependencies, risks,
   budgets and one owner per acceptance and evidence ID. Specify allowed and
   forbidden paths, checks, rollback and required real environments. Include
   acceptance-criteria.md in planFiles. Set MANIFEST to the draft manifest path.
4. `agent-lifecycle plan check --manifest "$MANIFEST"` checks structure and completeness.
   Resolve errors. For an authorized draft, select a fresh CANDIDATE directory.
   `agent-lifecycle plan freeze-prepare --manifest "$MANIFEST" --out "$CANDIDATE"`
5. Send the exact candidate, specification, declared inputs and evidence
   directly for independent review. Keep S0 review mandatory. Use full review
   when locality is uncertain or architecture or trust changes.
6. Return open findings and the reviewed revision. Require READY_TO_FREEZE
   before creating a reviewed lock. Freeze only matching independently approved
   inputs under separate authority. Use PLANNING_HANDOFF only after freeze
   with a verified lock and snapshot. A draft, validation or plan-only request
   grants no execution rights.

## Limits

Continue authorized steps without routine confirmation. Respect stricter limits.
Stop for a decision when authority or budget runs out, two review rounds leave
mandatory findings open, criteria or contract must change, or the same command
fails twice for the same reason. Warn on estimate overruns and retain valid results.
Preserve all attempts, elapsed time and cached input. Missing usage stays unknown.
Never raise limits without approval.
