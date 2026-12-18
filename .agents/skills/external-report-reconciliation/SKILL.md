---
name: external-report-reconciliation
description: Reconcile LLMwiki external reports, action-matrix status and lifecycle entries, remediation backlog items, improvement observations, and archive readiness against current repository evidence. Use for read-only audits of whether recommendations are implemented, partial, stale, superseded, awaiting release verification, operator-only, or ready for archive review.
---

# External Report Reconciliation

Use this file as the canonical reconciliation workflow. Keep role profiles and public docs as thin pointers to this workflow.

## Respect the Boundary

Read `AGENTS.md` first. Read `AGENTS.local.md` before inspecting full-vault surfaces such as `external-reports/`, local action matrices, remediation backlogs, or improvement observations.

In a public mirror, assume private reports and generated evidence may be absent. Use public-safe schemas, producers, tests, Make contracts, and documentation without inventing corpus or report contents.

Keep reconciliation read-only unless the user explicitly requests an official refresh, archive, close, or implementation lane. Never copy private report prose into public docs, tests, or fixtures.

## Use Current Authorities

Use `external-reports/report-line-action-digests.json` as local intake policy. Check generated evidence against its inputs before relying on it. Relevant evidence includes the following files when present.

- `external-reports/report-reference-manifest.json`
- `ops/reports/external-report-action-matrix.json`
- `ops/reports/generated-artifact-index.json`
- `ops/reports/artifact-freshness-report.json`
- `ops/reports/remediation-backlog.json`
- `ops/reports/task-improvement-observations/**/improvement-observations.json`

Read current schemas, runtime producers, and focused tests before using enum values or
recommending a lane. Read external-report lifecycle and action targets in
`mk/release-evidence.mk`, remediation-backlog targets in `mk/release-learning.mk`,
and artifact orchestration in `mk/artifact.mk`. Treat `mk/release.mk` as their umbrella
variable and include surface. Release and promotion authority remains in staged
`build/release/*manifest.json` evidence and official release gates.

## Reconcile

1. Identify the reports, recommendations, dates, or action IDs in scope.
2. Check generated-evidence currentness before trusting conclusions. Inspect artifact status, report status, currentness, source revision and tree fingerprint, input fingerprints, canonical freshness state, active-root coverage, and reference-manifest alignment.
3. Report stale or incomplete generated evidence before interpreting its totals.
4. Read relevant improvement observations so closed work is not reopened.
5. Trace recommendations to `ACTION_CATALOG`, the matrix, backlog, observations, and source/test evidence. Keep prose judgments separate. Report-wide regex matches alone cannot establish archive coverage. For each report, give its sanitized path or label, content SHA-256, type, intake status, and any operator-only rationale.
   - For `reviewed` intake, verify the report path and content hash, then trace exact line digests to actions in the intake record and report the verified `exact_mapped_action_ids`. A reviewed record can still contain unmatched recommendations.
   - For `legacy` intake, label heuristic and historical matches as such. Compatibility with archived reports cannot establish reviewed coverage for a new report. Never fall back to legacy matches to fill a missing, stale, or invalid required record.
6. Report candidate, covered, and unresolved counts by distinct line digest. Exclude operator context and verify that covered plus unresolved equals candidates. List `unmatched_recommendation_line_sha256` for lines needing a mapping and `unresolved_action_ids` for matched actions still open under the runtime status rules. A covered line can point to an open action.
7. Classify each item on four independent axes.
   - action status: use the current matrix schema values.
   - action lifecycle: use the current schema/runtime values.
   - evidence condition: `current`, `stale`, `missing`, `binary_operator_review`, or `prose_only`.
   - archive implication: `archive_ready`, `keep_active`, `operator_only`, or `not_requested`.
8. Report the runtime's `archive_recommended`, `archive_decision_code`, and `superseded_by` when available. Give an independent audit judgment alongside it. An explicit archive marker or a broader successor can justify retiring a report while work remains open. Verify the stated basis and trace each open action to continuing coverage before endorsing retirement. Explain any disagreement. Require complete per-report mapping for `archive_ready`.
9. Do not infer archive readiness from location, report counts, or implementation totals. For active narratives, use `keep_active` if required intake is missing, stale, invalid, or incomplete, if any recommendation is unmatched, or if open actions lack coverage elsewhere. Route binary or unreadable reports to operator review unless a verified extraction supports reconciliation. Treat the reference manifest as lifecycle evidence.
10. Recommend the smallest official next lane from current status reasons, planner output, and Make ownership. Do not substitute reconciliation for release proof.

## Result Discipline

Keep action status, lifecycle, evidence condition, and archive implication visibly separate. Surface stale or missing evidence, the minimal next action, and residual risk. Follow any stricter output contract supplied by the invoking role or user.
