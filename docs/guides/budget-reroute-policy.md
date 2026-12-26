# Budget reroute policy

For completed work in a v7 workflow, missing counters (`model-usage-unavailable`) and a token
overrun (`model-usage-token-overrun`) are warnings. Neither alone blocks
`task-result` or `task-accept`. Keep known usage, mark missing values as unknown
and use the overrun to plan future budgets. Evidence and independent review
are still required.

Before another model call, check the remaining authorization and resolve any
pending budget decision. A warning grants no additional spending authority.

## Modes

`agent-lifecycle-budget-exceeded-policy.v1` supports two decision modes:

- `manual`: pause in `WAITING_FOR_BUDGET_DECISION` and expose allowed operator
  actions.
- `auto`: choose one bounded action deterministically from the policy.

Budget accounting supports three resource modes:

- `metered`: requires a positive `budgetCapUsd`; optional
  `meteredAskThreshold` is advisory-only and must stay below the hard cap.
- `subscription`: requires `maxInvocations` plus at least one of
  `maxBillableTokens` or `maxWallSeconds`.
- `local`: uses the same resource caps as `subscription`, but does not require
  a USD cap.

`meteredAskThreshold` is valid only inside `budgetModes.metered`. Subscription
and local modes should use tokens, invocations and wall-clock caps; they must
not inherit currency-denominated thresholds.

## Check a manual policy before starting

Run `agent-lifecycle workflow budget-policy-check --policy policy.json`.
A valid policy still returns `PASS` and exit code 0. In 2.54, the optional
`warningCodes` field flags two cases.

- `manual-no-applicable-action` means the only action is `continue-same-route`,
  which cannot apply a new limit.
- `manual-no-critical-review-action` means the only remaining option is
  `reroute-cheaper`, which is forbidden for critical reviews.

The check has no task context. Confirm that an authorized action and its
required inputs are available before starting. The check does not change
the policy or lift a manual pause.

## Manual pause

```bash
agent-lifecycle workflow budget-decision \
  --state work/<run>/workflow/run.state.json \
  --task WS-01 \
  --operation-id budget-decision-WS-01-attempt-1 \
  --expected-revision 7 \
  --source-revision <git-sha> \
  --model-usage-receipt work/WS-01/attempt-1/model-usage-receipt.json \
  --budget-policy policies/budget-exceeded-policy.json \
  --receipt work/WS-01/attempt-1/budget-decision.json \
  --reason "route token cap exceeded"
```

The command writes `agent-lifecycle-budget-decision-receipt.v1`, moves the run
to `WAITING_FOR_BUDGET_DECISION`, and sets `blocker.code` to
`BUDGET_DECISION_REQUIRED`.

## Apply a decision

```bash
agent-lifecycle workflow budget-decision \
  --state work/<run>/workflow/run.state.json \
  --task WS-01 \
  --operation-id budget-apply-WS-01-attempt-1 \
  --expected-revision 8 \
  --source-revision <git-sha> \
  --action reroute-stronger \
  --decision-receipt work/WS-01/attempt-1/budget-decision.json \
  --route-decision work/WS-01/attempt-1/reroute-decision.json \
  --receipt work/WS-01/attempt-1/budget-decision-applied.json \
  --operator-identity-hash <redacted-operator-hash> \
  --reason "operator selected stronger route"
```

On successful application, a second immutable
`agent-lifecycle-budget-decision-receipt.v1` links the pending receipt to the
action, the operator identity in manual mode and, where applicable, the next
route decision or split packet.

In 2.54, applying `continue-same-route` with valid `--cap-deltas` after all
other checks returns `budget-cap-enforcement-unavailable`. The limits and
state revision stay unchanged. The run remains in `WAITING_FOR_BUDGET_DECISION`.

## Critical reviews

A successful pause records a pending decision. In automatic mode, if `criticalReview`
and `forbidDowngradeForCriticalReview` are true and the default is
`reroute-cheaper`, the policy selects the first allowed action from the ordered
list `reroute-stronger`, `split-task`, `continue-same-route`, `abort`. If none is
allowed, selection fails. If automatic selection yields `continue-same-route`,
ALK returns `budget-cap-enforcement-unavailable` before recording a pause.
The revision and reroute count stay unchanged. ALK does not fall back to
`abort`. Keep the original usage receipt for submitting completed work.
The refusal grants no new model call and leaves earlier pauses in place.

A critical review cannot use `reroute-cheaper` even when the policy disables
automatic fallback. If that action is selected, ALK returns
`budget-critical-downgrade` before recording the pause. Manual mode still
pauses for the operator. Check that the policy allows at least one action
that can be applied to the current task.

## Local configuration

Concrete provider names, subscription tiers, local model names, and personal
limits belong in host-local policy files or live evidence. Portable plans and
workflow state should carry neutral actions, redacted model hashes, and policy
digests.
