# Review Mesh: multi-model review

Review Mesh is an optional contract layer for checking the same bounded
artifact with several independent AI models. Each reviewer can use a different adapter/model binding.
It is useful when a plan wants more than one independent view on planning,
research or implementation evidence, but it is not part of the default lifecycle.

The adapters and models are unrestricted by product name: any available bindings may participate.
The built-in operator templates require independence
on both `host` and `model`. Multiple sessions of one model can be advisory, but
cannot satisfy that model-independence requirement.

The supported mode ids are:

- `leader-draft-multi-review`: one lead creates a draft plan or research result
  and independent reviewers check it.
- `parallel-research-synthesis`: several reviewers prepare independent
  research or plan candidates before synthesis.
- `implementation-audit-panel`: several auditors review implementation
  evidence after work is complete.

Release 1.41 added deterministic recommendation advice. Release 1.42 adds the
semi-automatic layer around it: assignment packets, reviewer result import,
synthesis and quorum validation. ALK still does not run reviewer adapters; the
operator or host wrapper runs them and returns evidence for import.

Release 1.46 adds operator templates and `review-mesh prepare`. The command
turns a task intake receipt, plan manifest or handoff into a local profile,
assignment packets and `agent-review-mesh-prepare-receipt.v1`. It still does
not start reviewers.

## Choosing the implementation reviewer

The optional host transports one approved packet and preserves its response.
An ordinary `review-mesh assign` packet identifies the subject but omits
the diff, acceptance criteria and test evidence. Local source checks do
not send those files to the model. A tool-free reviewer cannot run
`alk-verify` against the project using that packet alone. Use a separate
review with approved materials before accepting implementation work.

For the transport, use a trusted ALK checkout outside the project under
review. Match it to the revision used to build the installed package. The
wheel and sdist contain the core CLI. The checkout supplies
`tools/live_hosts/review_mesh_host.py`, its command catalog
`adapters/hosts.toml` and the built-in procedure `skills/alk-verify/SKILL.md`.
Keep their relative paths intact.

The optional Python HostRunner reads `.alk/config.toml` for the
`implementation-auditor` role in the `implementation-audit-panel` template's
`implementation-audit` phase. Provide this file for new launches.

```toml
[review]
engine = "auto"
cross_review = "different_model"
```

These defaults select a qualified `ars-review-implementation` runner when
available and otherwise select `alk-verify`. Use `"ars"` to require ARS or
`"builtin"` to require the built-in procedure. A failed invocation never
triggers another engine. A different model is required even on another
host. Set `cross_review = "different_host"` to require both. Stricter
Mesh profile requirements always apply.

Use `ReviewProcedure.load(plugin_root, name, runner)` for each qualified
procedure. The trusted host supplies a package outside the reviewed project.
The isolated runner receives immutable `procedure` data by keyword. Use
`procedure.skill` and the ARS `procedure.boundary` as private instructions.
Keep the approved packet on stdin unchanged. The qualification pins the
content of both files. A changed or incomplete bound procedure stops the
launch. Only omit the ARS binding when no qualified ARS runner is available.

For Devin 3000.18.13, use a fresh private Git root with an empty scratch
subdirectory. Write `procedure.devin_rule()` under the private root's
`.windsurf/rules/` as a Markdown file. From scratch, the host must confirm
via `devin rules list` and `devin rules show` that this is the sole active
rule, always on, with the exact approved body. Reject extra rules or uncertain
discovery. Only then attest the SHA-256 of the rule file as
`devinSoleRuleDigest` in the original and refreshed qualification.
Retain `HostRunner.devin_approval=(procedure, original_qualification_bytes)`
privately with the journal. Supply exactly one independent session source. Either provide the original
host-pinned `session_hash`, or pass a bounded local `read_session` callback
and attest `freshSessionStore = true` in the qualification. Use the same
private store and scratch directory for both reads. With the callback,
`devin list --format json --process-model in-process` must return an empty
list before launch and one entry for that exact directory after completion.
Its ID must match the ATIF export. A failed final read preserves the export
and prevents import. Replay never queries the live store.
On first import and replay ALK checks for the procedure once in ATIF system
text before the user packet. A mismatch retains the capture and blocks import.
This check cannot establish model compliance or isolation on its own.

For OpenCode 2.7.0, merge the result of
`tools.live_hosts.opencode_review.procedure_profile(procedure)` into the
trusted host's private configuration before encoding `OPENCODE_CONFIG_CONTENT`.
Use a fresh isolated environment with no inherited agents, plugins or project
configuration. The overlay selects the instructions for `alk-reviewer` and
denies tools globally and for that agent. It supplies no provider or model.
Keep configuration out of the packet, logs and repository. Check the actual
transport separately. Session export alone cannot prove which system
instructions reached the provider.

For OpenCode, provide a bounded local `Launch.read_session` callback,
leave `session_hash` unset and attest `freshSessionStore = true` in both
qualifications. Run the supplied session listing command in the same
isolated scratch directory and store. Expect no sessions before launch
and one matching `alk-review` session afterwards.

For a bound OpenCode 2.7.0 exit 1, the host recognizes a single
`provider.no-route` event as setup failure. A matching `step_start` followed
by `provider.auth` with status 401 or 403 signals provider refusal. The same
applies to `provider.free-limit` with status 429 and a nonnegative integer
`retryAfterMs`. The delay does not trigger an automatic retry. The host
uses complete JSONL events up to 64 KiB and ignores message text. Other errors
keep their original diagnostics. Neither signal produces a review verdict.

A single OpenCode process may repeat a provider request after HTTP 429.
The session export can omit the retry even on success. Keep the original
JSONL stream. If a matching `retry` follows `step_start` and exceeds the
single-response event limit, ALK reports `OPENCODE_RETRY_OBSERVED`.
Preserve the attempt, reconcile available usage and leave missing counts
unknown. Do not relaunch or import the export alone.

For measured usage, pass a private dictionary as `usage_by_attempt` to
`HostRunner.run`. Use one dictionary per journal. Each observed response
updates its attempt entry, including on replay. Do not add replay counts
or cached input to the total again. Check `warnings` for excess and unknown
counters. This report leaves the imported reviewer response and verdict intact.

The host provides canonical author and reviewer routes and isolated runners
with the procedures installed. Before approving the journal operation,
call `ReviewEngines.select` with the repository root, reviewer route and
profile's `crossCheckProfile.independencePolicy`. Include the returned pin
as `reviewPolicy` in the qualification and pass the same engines to `Launch`.
Reimporting a saved response needs no launch or current project config.
CLI assignment alone starts no provider. Release and security reviews
retain their separate procedures and quorum requirements.

## Stable schemas

- `agent-review-mesh-profile.v1`
- `agent-review-mesh-assignment.v1`
- `agent-review-mesh-result.v1`
- `agent-review-mesh-synthesis.v1`
- `agent-review-mesh-quorum-receipt.v1`
- `agent-review-mesh-quorum-validation.v1`
- `agent-review-mesh-recommendation.v1`

## Recommendation advisor

Use the advisor when the operator wants to know whether extra review is worth
the cost before accepting it into a plan:

```bash
agent-lifecycle review-mesh recommend --text "Research the architecture and write a plan"
agent-lifecycle review-mesh recommend --file task.md
agent-lifecycle review-mesh recommend --intake adapter-task-start.json
agent-lifecycle review-mesh recommend --manifest plan.manifest.json
```

The receipt can recommend `off`, `leader-draft-multi-review`,
`parallel-research-synthesis` or `implementation-audit-panel`. It records
phase coverage, reasons, required reviewer count, token/resource caps,
provider-neutral model class hints and a skip rationale when `off` is enough.

The recommendation is not execution authority. It does not activate blocking
gates, create assignments, enforce quorum, start model calls or launch host
CLIs. A reviewed frozen plan must opt in before Review Mesh can become required
evidence. It does not recommend bypassing review/freeze or asking ALK core to
launch adapters.

## Operator templates and prepare

Use `template-list` to see the built-in local templates:

```bash
agent-lifecycle review-mesh template-list
```

The current templates are:

- `leader-draft-review`: prepare plan-review packets for a lead draft.
- `parallel-research-synthesis`: prepare independent research packets before
  synthesis.
- `implementation-audit-panel`: prepare implementation-audit packets after
  task evidence exists.

Use `prepare` when you want ALK to create the profile and assignments in one
step:

```bash
agent-lifecycle review-mesh prepare \
  --intake intake.json \
  --template parallel-research-synthesis \
  --reviewer codex-example:architecture-reviewer:strong-reasoning \
  --reviewer claude-example:risk-reviewer:strong-reasoning \
  --reviewer opencode-glm-example:local-reviewer:local-strong-review \
  --out-dir work/review-mesh/plan-review \
  --out work/review-mesh/prepare-receipt.json
```

The reviewer ids are examples. Concrete model selection stays in the selected
CLI, such as Codex, Claude Code or OpenCode. In the portable ALK receipt, use
provider-neutral model classes such as `strong-reasoning` and
`local-strong-review`.

`prepare` writes `profile.json`, one packet per reviewer under `assignments/`,
and a receipt with `hostExecutionStarted: false`, `modelCallsStarted: false`
and `providerBrokerStarted: false`.

## Assignments, results, synthesis and quorum

After a reviewed plan opts in, ALK can coordinate Review Mesh evidence without
becoming a model broker:

```bash
agent-lifecycle review-mesh profile --profile-id rm-profile --out rm-profile.json

agent-lifecycle review-mesh assign --intake adapter-task-start.json \
  --profile rm-profile.json \
  --mode leader-draft-multi-review --phase plan-review \
  --assignment-id RM-1 --reviewer-id claude-reviewer --out rm-assignment.json

agent-lifecycle review-mesh import-result --profile rm-profile.json \
  --assignment rm-assignment.json --reviewer-output reviewer-output.json \
  --out rm-result.json

agent-lifecycle review-mesh synthesize --profile rm-profile.json \
  --result rm-result-a.json --result rm-result-b.json --out rm-synthesis.json

agent-lifecycle review-mesh quorum --profile rm-profile.json \
  --synthesis rm-synthesis.json --min-reviewers 2 --out rm-quorum.json
```

Use `review-mesh import-result --check-only` with the same inputs and omit
`--out` to validate offline. Success returns only `{"projectionValid":true}`.
This checks importability and grants no vote or approval. Free text still
screens absolute paths. In a finding, express JSON Pointer references as
segments of a declared result schema (v1 or v2). The supported leaves are
`budgetUsage` with `invocations`, `inputTokens`, `outputTokens` or `wallSeconds`,
and `roundParticipation` with `eligible`. Supply each once in a nonempty list.
References name schema fields and do not attest to observed values.

```json
{
  "verification": "Compare usage and eligibility",
  "verificationFieldRefs": {
    "schemaVersion": "agent-review-mesh-result.v1",
    "fields": [["budgetUsage", "invocations"], ["roundParticipation", "eligible"]]
  }
}
```

Assignments are compact packets for host-owned reviewer execution. Imported
results redact secret-like markers and reject local absolute paths unless the
plan explicitly allows local evidence references. Synthesis records agreement,
conflicts, accepted findings, rejected findings and unresolved findings.
Quorum receipts can block freeze, implementation audit or final audit only when
the frozen plan declares Review Mesh as required for that phase.

For command-by-command examples for common tasks, see the
[Review Mesh workflow scenarios](../guides/review-mesh-workflow.md).

## Thread context as a review source

The optional [thread bridge](optional-thread-bridge.md) can import a selected
host-thread result as the `optional-thread-context` source role. This is useful
when a reviewer needs decisions or research from another host thread:

```bash
agent-lifecycle thread request \
  --operation read \
  --target-hash <thread-reference-hash> \
  --out work/thread/read-request.json
agent-lifecycle thread import \
  --request work/thread/read-request.json \
  --receipt work/thread/read-receipt.json \
  --out work/thread/context.json
```

The imported content can inform a reviewer packet or episode retrieval. Its
role remains optional context, with `sourceOfTruth: false` and `proof: false`;
it cannot replace a plan, acceptance evidence or quorum result.

## Contract rules

Review Mesh is fail-closed and provider-neutral:

- disabled by default;
- enabled only by an explicit reviewed plan;
- advisory unless the frozen plan opts into blocking use;
- budgeted by tokens, invocation count and wall-clock resources;
- not a canonical USD-cost surface;
- independent by neutral `hostIdentityHash` and `modelIdentityHash` values;
- concrete provider, model and account names are not portable identity fields.

After an authorized review completes, ALK reports usage above an estimate in
`warnings` with the field, limit, actual usage and excess. Use this information
to plan future budgets. An overrun alone never changes the verdict, rejects
the result, removes a vote or requests a retry. ALK still checks completeness,
profile integrity, usage evidence and reviewer independence. A new call requires
its own admission decision.

The implementation reuses the existing optional cross-check semantics for
budget caps and independence evidence. Review Mesh adds lifecycle-specific mode
ids and receipts around those checks rather than creating a second review
engine.

## Boundaries

Review Mesh does not bypass specification review, plan freeze, implementation
audit or final proof. It can add evidence only when a task or plan asks for it.
Host CLIs, provider credentials, model selection and reviewer execution remain
adapter-owned or operator-owned.

Review Mesh is never mandatory by installation or by task wording. It becomes
mandatory only when a reviewed frozen plan explicitly requires blocking quorum
for a named phase. Without other models, leave it off or use ordinary
single-reviewer advice. If a frozen plan already requires independent quorum,
the missing capacity is a blocker until the plan is revised and refrozen.

## Bounded review rounds and finding dispositions

A plan can set `maxPlanReviewRounds` from 1 through 10. This budget applies to
plan and Review Mesh synthesis, not to workflow task attempts governed by
`maxTaskAttempts`. Exhausting the round budget with an open `MEDIUM`, `HIGH`,
`CRITICAL` or `BLOCKER` finding returns `REPLAN_REQUIRED`, `SPLIT_REQUIRED`,
`OPERATOR_DECISION` or `BLOCKED`; it never synthesizes acceptance.

Reviewer participation requires a schema-valid `agent-review-verdict.v1` bound
to a complete, blocking-eligible `agent-external-job-result.v1` from a
successful terminal job. `NO_FINAL_VERDICT`, a successful process exit or a
findings-only import can be measured, but cannot count toward participation or
acceptance.

Each imported finding is joined to one immutable
`agent-finding-disposition.v1`: `CONFIRMED`, `REJECTED`, `UNAVAILABLE` or
`APPROVAL_REQUIRED`. Review Mesh buckets and reviewer agreement do not close a
finding. Only a matching `REJECTED` disposition makes an open false positive
non-blocking; undisposed or other open Medium-or-higher findings remain
blocking.

Reviewer `reproduction` text remains untrusted advice. It can create an
`agent-finding-check-proposal.v1`, but execution requires a separately approved
and frozen finding-check binding through the existing shell-free process
boundary. Reviewer text never becomes argv.

See [evidence independence](evidence-independence.md) for statistical claims
and [review efficiency](review-efficiency.md) for advisory cost metrics.


## Bounded review handoff

```bash
agent-lifecycle review-mesh prepare --manifest plans/review/plan.manifest.json --template leader-draft-review --review-input review-input.json --repository-root . --out-dir work/review-01 --out work/review-01-receipt.json
```

The optional `--review-input` activates the 2.19 local handoff contract; existing
prepare/import calls without it retain their legacy behavior. It requires an
explicit manifest, repository root and entirely new output directory. All inputs
and output footprints are checked before mutation. A packet is not a reviewer
launch, delivered message, review vote or execution authorization.

The inventory is `agent-review-input-inventory.v1`, with these required fields:

| Field | Contract |
| --- | --- |
| `sourceRevision`, `phase` | Exact manifest base revision and selected review phase. |
| `scope` | Exactly `kind`, `taskIds`, `changedPaths`, `acceptanceIds`, `evidenceIds`; required task AC/EV IDs must match the manifest. |
| `inputs` | 1–64 unique IDs and repository-relative regular paths, each with actual `bytes` and SHA256; no aliases or private host inputs. |
| `previousFindings` | Up to 128 typed findings with unique IDs; negative history is retained. |
| `reviewChain` | Ordered `area`, `integration`, `final`; each has integer `roleSlots` 1–64 and `remediationSlots` 0–16. |
| `authorityRefs`, `budgetRefs` | Nonempty unique references to declared input IDs, not newly invented authority. |

`PLAN_PACKAGE` requires every declared plan file except the reserved pending
review if it does not yet exist. `TASK_CHANGESET` requires the current Git
change-set paths in the selected frozen write ownership relative to the manifest
base revision. Every required source path and evidence ID must occur in the
inventory. Missing/deleted inputs, stale revision/phase/digest/size, duplicate
IDs/paths, traversal, links, credential metadata, unsupported constraints and
colliding outputs refuse. Use existing intake/plan identity; do not substitute
an unchecked summary for source authority.

Optional per-input `ranges` contain ordered nonoverlapping `{start,end}` byte
offsets. The default covers the full file. There are at most 64 ranges per input
and 8 MiB total input; the index is capped at 64 KiB and each reviewer packet at
96 KiB. Split oversized work before preparation. The reading index carries range
hashes and chunk counts. `iter_reading_ranges(root, index)` verifies input and
range identities and yields at most 8192 bytes per chunk, including single-line
JSON. Retain all declared required ranges for the actual reviewer; an incomplete
review must not be accepted as full review.

Outputs are a profile, assignment packets and `reading-index.json`; source bytes
are referenced, not copied into the prompt. Reviewer identity is excluded from
the shared subject and included in each assignment digest. Reassignment changes
the assignment, not the subject. Repository-relative paths support relocation
only when every input byte is also available under the new root. The index marks
`SOURCE_REVISION_MATCH`, `LOCAL_ONLY`, `LOCAL_CHANGES_REQUIRED` or
`UNAVAILABLE_REQUIRES_LOCAL_INPUT` against the pinned Git revision. A Git clone
alone is insufficient for local/uncommitted inputs. `localCompleteness: true`
means local preparation succeeded; `remoteDeliveryObserved: false` remains false.

## Prepared raw response contract

Prepared packets carry one versioned `responseFormat.contract` and a generated
example validated through the same importer. The example is SKIPPED and
`exampleIsCompletion: false`; it is format guidance only. Return actual findings
and null for unknown usage. Raw `reviewer-output.v1` and normalized
`agent-review-mesh-result.v1` are different contracts.

Every opted-in response requires `schemaVersion`, `status`, `findings`,
`contractDigest`, `subjectDigest` and `assignmentDigest`. The default coverage
extension requires a JSON array of every declared changed path exactly once.
String, missing, non-string, duplicate, extra or incomplete coverage refuses.
Wrong raw version, stale identity/digest or a changed requested contract refuses
before a result file is created. Negative findings remain negative; coverage is
still a caller declaration, not proof of independent reading.

One optional extension is
`responseExtensions: {coverage: {type: "array", paths: [...]}}`, with normalized
unique paths; unknown extension names/types/keywords refuse. An optional explicit
`responseContract` must exactly equal the generated contract. This extends the
existing raw collector rather than introducing a generic schema engine. A valid
normalized import is not an accepting task audit or an attested independence
receipt. See [safe artifact authoring](safe-artifact-authoring.md).

## Optional remedy selection (2.46)

The remedy profile is off by default. Existing v1 artifacts and digests stay unchanged when it is absent. Under the frozen `reviewMesh` policy, `remedyProfile` is a closed `agent-review-remedy-policy.v1` object: `mode` (`advisory` or `required`), sorted selected `phases` (`freeze`, `implementation-audit`, `final-audit`), `maxProposalsPerFinding` (1–3), `roleScopes` and `policyDigest`. Each role scope has `role`, `modules`, `paths` and `checkIds` and maps an existing frozen required role. Compute the digest with `canonical_digest` over all policy fields except `policyDigest`. Required phases also require their containing Review Mesh gate. A local suggestion or installation never enables it.

Use existing `review-mesh prepare` with the complete manifest, `--review-input` inventory, current authority inputs and repository root. Preparation maps `plan-review` to native `freeze`, binds the complete policy and negotiates `reviewer-output.v2` plus the remedy response extension. Unselected phases retain v1. Direct required assignment without that complete prepared contract refuses.

Every v2 finding has a stable ID and either `AVAILABLE` proposals or `UNAVAILABLE` with a reason. One proposal is enough. A proposal contains `proposalId`, concrete inert `action`, relative `paths`, `rationale`, bounded `risks` and requirement-derived `checks` (`checkId`, `expectation`). Proposal commands, patches and migration text are never executed. Validate both original and redacted shape; decisions bind the normalized proposal actually selected. `UNAVAILABLE` remains unresolved.

The coordinator supplies `agent-review-remedy-decisions.v1`, preserving exact finding/result/assignment/review origins, the selected proposal, reasons and comparison of every actual unselected alternative. No extra alternative is mandatory. Selection grants no execution, finding closure, task acceptance or finalization. Existing independently validated finding dispositions remain authoritative.

Existing commands gain these optional inputs:

```text
review-mesh import-result --profile profile.json --assignment assignment.json --reviewer-output raw.json --remedy-evidence evidence/index.json
review-mesh synthesize --profile profile.json --result result.json --remedy-decisions decisions.json --remedy-evidence evidence/index.json
review-mesh quorum --profile profile.json --synthesis synthesis.json --min-reviewers 1 --remedy-evidence evidence/index.json
```

When cumulative accounting is required, supply the session-bound receipt
and independent evidence of its source. Omitted fields and `null` inside
`usage` are unknown and produce a warning. Preserve previously known
counters and receipt order. Measured zeros stay zero. Missing telemetry
grants no authority for new calls.

For intermittent counters, pass the ordered history of qualified receipts
in `sessionUsageContext.previous` through the last measurement of each counter.
A single previous receipt still works for uninterrupted telemetry.
The validator returns known minima in `knownUsageFloor` separately from the
current measurements. A lower subsequent reading still fails validation.

Raw imports remain unqualified candidates. The separate typed participation wrapper binds `assignmentDigest`, `rawOutputDigest`, existing `participation`, `independentEvidence` and `sessionUsageContext` under `agent-review-remedy-participation.v1` with `qualificationDigest`. Existing validators must qualify an actual successful terminal job, structured review verdict, independent producer and a scoped provider receipt; self-reported identities or a hash wrapper alone are insufficient. The qualified result retains the original candidate. Fixtures are UNIT_ONLY and do not prove live execution.

The closed `agent-review-remedy-evidence.v1` index contains sorted unique `{kind,path,sha256,digest}` artifact references and `bundleDigest`. Allowed kinds are assignment, result, decision, participation, disposition, recheck, delta, dependency, validation-selection, finding-binding, finding-evidence, manifest, lock and state. Paths are portable repository-relative files; symlinks, stale bytes, wrong types, duplicates, overflows and digest mismatches refuse. It excludes itself and enclosing synthesis/quorum to avoid cycles. Limits include 256 findings/decisions, 32 results/roles, 3 proposals, 512 artifact references, 8 MiB per loaded artifact and 64 MiB total. Smaller existing caps still apply; nothing is truncated.

Repair rechecks preserve separate original/current review epochs, adjacent native attempts and actual Git snapshot/delta lineage. The audit consumer recomputes the existing read-only delta. Proven impact maps to the affected required role union; missing, stale, protected or unmapped impact requires `FULL_AUDIT_REQUIRED`. A qualified substitute needs the original/replacement identities, exact role and reason. An implementer cannot independently accept its own fix. If native repair lineage is unavailable, obtain a fresh full current review and decision set. Final audit always remains fresh and full. No savings are claimed without comparable measurements.

The actual terminal review verdict also carries a closed `reviewMeshBinding` with `assignmentDigest`, `profileDigest`, `responseContractDigest`, `rawOutputDigest`, `sanitizedOutputDigest` and `findingsDigest`. The successful terminal job output digest covers that verdict including these bindings. A collector must emit them prospectively; adding a wrapper after completion cannot qualify unrelated raw output. Native preparation separately binds exact source revision and manifest-derived source lineage.
