# Step 8 — Log failure groups only

After analysis/action dispatch and before reporting or notifications, **drop
all stage-level failures first**. Filter `entity_kind: stage` before validating
analysis inputs or building groups. Only test-level cases enter Step 8 logs.
Then group
recommended-waive cases by verified originating error and mechanism. Preserve
each `(entity_name, platform)`, its full error, analysis, evidence, failing
executions and recommended actions.

**Current mode is logging only.** This supersedes the earlier authorization
for automatic nvbug creation and waive PR creation. Do not search, create,
link, modify or comment on nvbugs; do not call waive preview/create APIs or
create/merge PRs in Step 8. Do not access or change the existing bug/PR registry.
Previously created bugs, PRs and receipts are left untouched. Bug references
already present in analysis inputs may be included in the local group log.

## Grouping

Set `error_signature` in each analysis to an evidence-backed root exception /
assertion plus originating symbol/callsite and verified cause or incident.
Use the same signature across cases/platforms only when the full errors
support the shared mechanism. Generic wrappers such as `Executor worker
returned error` or `Test terminated unexpectedly` are insufficient.

Preserve original full errors as evidence; normalize changing addresses,
timestamps and build IDs in the signature. Without a signature, the helper
conservatively groups essentially identical full-error text after whitespace
and address normalization. No verified error means an explicit local blocker,
not an invented group.

Carry `entity_kind` from detection inputs into action, analysis and execution
records. Stage exclusion applies if any matching record marks the entity as
`stage`; do not infer entity type from a missing platform or a name pattern.

Inputs use `results` arrays keyed by `(entity_name, platform)`:

- Actions: `entity_name`, `platform`, `handler`, `actions`.
- Analyses: `entity_name`, `platform`, `error_signature`, `full_error`,
  `reasoning`, `evidence_files`.
- Executions: normal `fetch_execution_details.py` output.

Only `propose-waive` / `propose-temporary-waive` cases enter this step's groups;
infra, PR-own defects and fixed regressions retain the existing exclusions.
Recommendations remain proposals.

## Run locally

```bash
python3 <skill_dir>/scripts/ensure_waive_bugs.py \
  --actions-json <run_dir>/actions_<date>.json \
  --analyses-json <run_dir>/analyses_for_bugs.json \
  --executions-json <run_dir>/exec-<date>.json \
  --out <run_dir>/failure_groups.json
```

The command now logs groups without constructing an API backend, loading
credentials or reading/writing the tracking registry. `--dry-run` is accepted
as a compatibility alias; `--apply` is rejected before reading any inputs.
`--state-file` is accepted for older callers but is not accessed.

Outputs stay inside RUN_DIR:

- `failure_groups.json`: group IDs, verified signatures, original members,
  analyses, executions, recommendations and `external_actions_performed: false`.
- `failure_groups.md`: readable group summary.
- `error-groups/<group_id>/result.json`: evidence for each group.

Periodic per-case workers defer Step 8 to the round finalizer. It groups all
completed cases once, writes these local artifacts, and includes the grouping
summary in the completed-round report before the usual subscriber notification.
The periodic finalizer asks the agent only to prepare consolidated input files;
the service executes the local dump command without `--apply` or registry access
and validates its logging-only receipt. It writes empty dumps for completed
rounds with no eligible cases and records both creation-enabled flags as false.
It performs no bug or PR operations. Normal report/publish/notification steps
retain their own user authorization rules.
