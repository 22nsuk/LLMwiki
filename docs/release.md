# Release Workflow

Release work is evidence-driven. Converge targets update local-only reports;
check targets verify that already-generated evidence is current.
Release authority is staged so each manifest answers one question:
`build/release/release-run-manifest.json` says whether the current commit is
runnable, `build/release/release-sealed-run-manifest.json` says whether the
source ZIP and sidecars are sealed evidence, and
`build/release/release-auto-promotion-ready-manifest.json` says whether the
result can be promoted without operator intervention.

The release source ZIP is distinct from both the full local vault and the
public export. See [repository-surfaces.md](repository-surfaces.md) for the
surface comparison; this document owns release evidence and staged authority.

## Distribution Policy

Git checkouts at a selected commit or tag are the standard installation path.
Run `make dev-install` in that checkout to install the locked dependencies and
the local Python package. Verified source archives and their evidence bundles
are the release handoff path. Keep private vault inputs on their designated
surfaces; a public checkout does not supply full-vault release authority.

The project does not operate a PyPI publication channel. No PyPI account,
Trusted Publisher, publishing token, or `pypi` deployment environment is needed
for this workflow. Python dependency installation still uses the canonical
package index, and `pyproject.toml`, `uv.lock`, package builds, dependency review,
SBOMs, and provenance checks remain part of maintenance.

Package metadata includes `Private :: Do Not Upload`, which
[makes PyPI reject an upload](https://packaging.python.org/en/latest/guides/writing-pyproject-toml/#classifiers).
This classifier does not change the public source license or prevent direct
wheel installation.

The full-vault operator runs the verification gates with `make release-handoff`.
The Release workflow verifies that handoff and builds the Python distributions
in `verify-clean-release`. The `release-artifacts` job
verifies the source, evidence, and distribution bindings, uploads the verified
workflow artifacts, and attests their provenance.
Its OIDC permission is used for GitHub artifact attestations. It does not upload
packages to an index. Wheel installation alone does not provide the repository's
Make targets, tests, or vault inputs.

Changing the distribution channel does not waive runnable, sealed, or
auto-promotion evidence. The full-vault gates still block release artifacts when
that evidence is missing or stale. Reconsider PyPI only if concrete external
consumers require it and an installed-package workflow and compatibility policy
are supported and tested.

## Common Targets

- `make status` / `llm-wiki-status`: read-only operator status surface. It
  renders source closeout, sealed run, public summary, lockfile freshness,
  learning signoff, goal runtime certificate, and remote sync as one 7-line
  view without writing new authority evidence. Remote sync is read from live Git
  state, not from a stale release-run manifest sidecar. Lockfile freshness uses
  the canonical-index lock check, while the line detail also exposes ambient
  baseline lock-check status and the normalization step when those differ.
- `make release-check`: check-only release gate for the current tree.
- `make release-check-all-surfaces`: release check plus public policy and public export checks.
- `make release-run-ready`: one command to verify the current committed tree,
  emit canonical report-contract and full-suite test summaries, refresh/reuse
  current public-check evidence,
  refresh/reuse current full release-smoke evidence, refresh/reuse current
  source ZIP, source-package smoke, and clean-extract replay evidence, then
  write the runnable release-run manifest. It removes any older
  auto-promotion-ready manifest before refreshing runnable authority.
- `make release-run-ready-plan`: cheap read-only planner for the runnable stage.
  It records stale evidence causes and the minimal next target before a full
  run-ready refresh spends test/package cycles. It writes a local plan sidecar
  only; ignored evidence remains release-lane context, not public source. Reuse
  requires schema-valid evidence with matching producer, currentness,
  source-fingerprint, revision, and lane-specific semantics. Its stdout and
  JSON sidecar expose summary mode, duration-budget status, reason codes, and
  exact next targets; the runnable authority still belongs to
  `make release-run-ready`.
- `make release-run-ready-plan-check`: check-only form of the planner that fails
  when existing evidence is not reusable.
- `make release-run-ready-check`: revalidate the existing manifest against the
  current HEAD, source fingerprint, source ZIP, and source-package smoke report.
  Source-tree drift failures print the expected fingerprint, current
  fingerprint, changed-after-generated-at sample, and
  `minimal_remediation_target=release-run-ready`.
- `make release-sealed-run-ready-plan`: inspect runnable authority evidence and
  write the cost-aware action plan for sealing without rerunning stage 1. The
  planner requires both current passing run-ready evidence and current passing
  auto-promotion preseal evidence before it spends work on sealed sidecars.
- `make release-sealed-run-ready`: build sealed sidecars, including the sealed
  operator summary diagnostic, write the operator-free sealed post-seal
  attestation, run the sealed rehearsal check, and write the sealed-run
  manifest. It requires current passing runnable evidence and does not rerun the
  runnable stage. The operator summary is generated for Stage 3 reuse, but it is
  not part of the sealed-run authority sidecar set. Archived or preserved stale
  sidecars must also stay out of that active authority set and remain explicit
  non-authoritative evidence only. It also removes any older auto-promotion-ready
  manifest before refreshing sealed authority.
- `make release-sealed-run-ready-check`: revalidate existing sealed evidence
  without rerunning tests or rebuilding the package. This check and
  `make release-auto-promotion-ready-check` require an existing schema-valid
  passing manifest. Each compares its full decision and input identities with
  a fresh in-memory calculation. Only the generation and matching check time
  may differ. Missing, malformed, blocked or stale evidence fails the check.
  Neither command creates or replaces the manifest. Use the corresponding
  target without `-check` to generate a new decision.
- `make release-auto-promotion-ready-plan`: inspect preflight, runnable,
  preseal, sealed, operator, auto-improve, goal-run status, and goal-runtime
  certificate evidence and write the cost-aware action plan for the promotion
  verdict.
- `make release-auto-promotion-goal-run-id-guard`: resolve the release
  goal-run binding and record final verification diagnostics. Explicit
  `GOAL_RUN_ID` values are accepted when they do not contradict current
  goal-run evidence; omitted values may still be inferred from matching current
  verified `goal-run-status` plus `goal-runtime-certificate` evidence. Missing
  or unverified certificate evidence is recorded as a final promotion blocker,
  not as a preflight bootstrap blocker. The Makefile default
  `auto-improve-trial` is only tolerated as an unselected input; it is blocked
  if it would become the effective release auto-promotion run id.
- `make release-auto-promotion-preflight`: refresh cheap unattended-promotion
  blockers before spending full run-ready cycles. It first runs the goal-run id
  guard, refreshes the external-report action matrix and generated-artifact
  index body without pulling in the broad generated-core writer set,
  refresh-checks fast smoke, refreshes the
  selected report-contract summary for changed test fingerprints, then runs
  artifact freshness and checks remediation, learning revalidation, and
  auto-improve readiness without building release artifacts, sealing, or
  creating runtime-trial evidence. It removes any older final ready manifest
  before writing new preflight evidence.
- `make release-auto-promotion-safe-cleanup-cleanup-only`: normalize safe
  generated evidence before preseal. It removes stale goal-runtime transients,
  cleans tmp JSON candidates, backfills schema-backed historical run artifacts,
  and refreshes generated-artifact index plus artifact freshness without running
  fixed-point.
- `make release-auto-promotion-safe-cleanup-finalize`: run the optional
  ZIP-bound external-reference, batch-manifest, and fixed-point lane. The
  legacy `make release-auto-promotion-safe-cleanup` target remains a wrapper for
  cleanup-only plus this explicit finalize step.
- `make generated-artifact-retention-clean`: dry-run a retention-aware cleanup
  of regenerated local residue. Pass `GENERATED_ARTIFACT_RETENTION_CLEAN_APPLY=1`
  only when you intentionally want to remove allowlisted ignored residue such as
  source-package extracts and local tool caches; current release authority,
  private corpus roots, and run provenance are retained. Ignored run logs with
  missing, malformed, or path-incomplete fingerprint evidence are reported as
  `retention_blockers`; apply mode leaves them in place while deleting only
  candidates already classified as safe.
- `make command-log-summary-backfill`: prepare legacy run stdout/stderr for
  retention cleanup by writing schema-backed `command-log-summary.json` files
  and capped `*-trace.txt` streams, rewriting same-run executor/timeout/ledger
  references to those traces, refreshing run-artifact fingerprints, and then
  reporting retention status. Use `COMMAND_LOG_SUMMARY_BACKFILL_APPLY=1` with
  `COMMAND_LOG_SUMMARY_BACKFILL_ALL=1` or a specific
  `COMMAND_LOG_SUMMARY_BACKFILL_RUN_ID=<run-id>` to mutate evidence. Add
  `COMMAND_LOG_SUMMARY_BACKFILL_INCLUDE_RUN_COMMANDS=1` and
  `COMMAND_LOG_SUMMARY_BACKFILL_CLOSE_PROMOTED_UNREFERENCED=1` only when
  promoted finalized runs should be closed for retention. Raw deletion also
  requires `COMMAND_LOG_SUMMARY_BACKFILL_DELETE_RAW=1` plus
  `COMMAND_LOG_SUMMARY_BACKFILL_OPERATOR_CONFIRMATION=CONFIRM_COMMAND_LOG_RAW_DELETE`;
  it removes only non-empty raw command logs already classified
  `delete_allowed=true` by the retention report.
- `make release-auto-promotion-preseal`: refresh clean closeout, strict
  same-fingerprint cohort, remediation, learning, and auto-improve diagnostics
  before the runnable and sealing stages. It refreshes cheap cohort inputs such as
  bootstrap, registry, fast smoke, generated index, artifact freshness, and
  external report references through the safe cleanup lane, then refreshes
  auto-improve readiness after those sealed-batch inputs settle so strict
  cohort checks do not read stale release-gate blockers. It does not check or
  rewrite run-ready evidence. It removes any older final ready manifest, writes
  the strict cohort before the final fixed-point, cleans temporary JSON, and
  leaves the preseal authority writer terminal after fixed-point finality.
  Its readiness checkpoints use an exact revision/tree/input currentness check;
  the expensive readiness writer runs only when that check fails.
- `make release-auto-promotion-operator-summary`: manual fallback to refresh the
  cheap build-local operator diagnostics used by the promotion verdict when
  sealed sidecars are already current. It invalidates the final ready manifest
  because the operator diagnostic is a Stage 3 input.
- `make release-auto-promotion-ready`: low-cost promotion check that reads the
  current runnable and sealed manifests, reuses the sealed operator summary
  diagnostic, directly verifies current goal-run status plus goal-runtime
  certificate evidence, and decides unattended promotion. It never cascades into
  the lower runnable or sealing stages.
- `make release-auto-promotion-ready-check`: revalidate the existing
  auto-promotion manifest inputs without recomputing expensive evidence.
- `make release-converge`: mutating evidence convergence for release reports.
- `make release-evidence-refresh-fast`: lightweight report refresh that accepts
  only current or same-tree test evidence. It never falls back to pytest; source
  changes fail fast and require the explicit owning test or source-ready prepare
  lane.
- `make release-converge-preflight`: first refreshes the narrow
  `generated-artifact-script-output` lane so `ops/script-output-surfaces.json`
  is current as a material output/fallback registry before report-contract
  summaries or release smoke can read it.
- `make release-converge-all-surfaces`: convergence plus public policy/export refresh;
  terminal finality runs once, after fast/full smoke, public-check, and full-suite
  evidence are current. The fixed-point graph cleans staging diagnostics and
  refreshes the local-only operator summary as its final declared writer before
  finality attestation.
- `make release-source-ready`: source-ready commit flow. Non-finality convergence
  happens in `release-source-ready-prepare` before the commit. The dedicated
  `release-post-commit-rebind` lane then rebinds same-tree test evidence without
  executing pytest or collect-only, refreshes revision-sensitive smoke evidence,
  runs terminal finality once for the committed HEAD, and lets the fixed-point
  graph update the local-only operator summary. If the source tree changed after
  preparation, it fails immediately and requires a new prepare pass instead of
  silently starting an expensive suite.
  `release-post-commit-finalize` checks that authority before
  `release-source-ready-post-verify` runs as a write-free check.
- `make release-post-commit-finalize`: official post-commit evidence suffix for
  source-ready commits. It runs check/current-only surfaces, writes the
  post-commit readback report, then leaves `release-closeout-finality-verify` as
  the final Make invocation. It fails if source fingerprint or source contract
  paths drift. Its public evidence check reuses the same full public-suite
  configuration produced by `release-converge-all-surfaces`. Dirty tracked
  generated evidence is `attention` and points back to
  `release-source-ready-prepare`. It does not refresh full pytest evidence,
  staged authority manifests, report writer clusters, or action lifecycle
  cleanup. It also does not replace `release-run-ready`,
  `release-sealed-run-ready`, or `release-auto-promotion-ready` authority.
  When those staged authority sidecars, including the final
  auto-promotion-ready manifest, are stale or missing, the top-level
  post-commit status may still pass while `authority_readback.status=attention`
  names the owning authority target.
  `make head-aligned-evidence-converge` is a compatibility alias for this target.
- `make release-authority-settle`: explicit staged-authority writer lane for
  unattended promotion after release evidence is current. It verifies the goal
  run, writes preflight and preseal evidence, then requires
  `release-authority-finality-current-check` to pass before writing run-ready,
  sealed-run-ready, and auto-promotion-ready authority. The archive-candidate
  gate after Stage 3 is read-only and invokes only
  `archive-execution-manifest-check`; it does not refresh the action matrix or
  generated index. The remaining authority checks and post-commit verification
  are also read-only, and there is no terminal post-ready finality refresh. A
  blocked ready verdict is preserved through those checks.
  It does not regenerate long-tail report producers; run
  `make release-evidence-converge` or the owning evidence refresh target first
  when stale generated reports are the blocker.
- `make changed-path-minimum-plan`: advisory changed-path cost planner. It reads
  `ops/test-lane-registry.json` and the current git diff by default. Set
  `WORKFLOW_DEPENDENCY_PLANNER_CHANGED_FILES_MANIFEST` to use an explicit
  manifest instead. It emits minimal suggested commands and deterministic
  duration-budget status, and always marks the final full release proof as still
  required through the registry-owned explicit checkpoint command, currently
  `make release-run-ready`.
- `make changed-path-minimum-test`: writes that plan and executes its deduplicated
  command specs once, in order. The executor accepts only registry-owned Make
  targets and cache-safe focused pytest commands, does not invoke a shell, stops
  on the first failure, and never runs the final checkpoint commands.
- `make release-evidence-converge`: authoritative clean release evidence convergence.
- `make release-evidence-closeout-sealed`: check-only sealed packaging lane for an
  already source-ready tree. It must not run mutating source/evidence convergence;
  zip-bound sealed evidence is written as sidecars under `build/release/`.
- `make release-smoke-fast`: developer/package precheck, not canonical release
  evidence. Preflight, preseal, and goal-run admission may refresh it to keep
  archive schema/currentness diagnostics cheap before expensive release
  evidence is attempted.
- `make release-smoke`: canonical release evidence for the full smoke report at
  `ops/reports/release-smoke-report.json`.
  Source-package smoke runs registry and wiki lint checks in release-archive
  profile because public source ZIPs intentionally omit `raw/`, `wiki/`, and
  `system/`; missing private corpus surfaces must not become release-smoke
  blockers. Public-code review candidates, including Python function-budget
  candidates, remain visible in the smoke diagnostics.

## Recommended Order

1. Before committing a changed source tree, run `make changed-path-minimum-test`
   for the executable minimum lane, or `make changed-path-minimum-plan` for a
   read-only preview, then run `make release-converge-preflight`
   or the full `make release-source-ready` flow. This keeps
   the `ops/script-output-surfaces.json` material output/fallback registry
   current in the same source commit instead of requiring a follow-up
   generated-artifact commit. Release run/seal tooling still does not push
   automatically.
2. If unattended promotion is the intended outcome, run
   `make release-auto-promotion-preflight` before the expensive runnable stage.
   You may pass `GOAL_RUN_ID=<goal-run-id>` explicitly, but if it is omitted the
   goal-run id guard can infer the effective id from current matching global
   run/certificate evidence. Missing verified runtime evidence is carried as a
   final promotion blocker; it does not stop this diagnostic bridge from
   proving cheaper release blockers.
3. If unattended promotion is the intended outcome, run
   `make release-auto-promotion-preseal` before the runnable stage. As with
   preflight, an explicit `GOAL_RUN_ID=<goal-run-id>` is allowed but the guard
   can infer the effective id from verified global evidence. This includes
   `make release-auto-promotion-goal-run-id-guard` and
   `make release-auto-promotion-safe-cleanup-cleanup-only`; run the cleanup-only
   target directly when you need to settle safe generated evidence before
   retrying preseal.
4. Require `make release-authority-finality-current-check` to pass, then run
   `make release-run-ready-plan-check` when you want a cheap runnable-stage plan
   without refreshing local evidence. Run `make release-run-ready` from the
   committed tree when the planner is ready or when you intentionally want the
   runnable authority stage to refresh the required evidence.
5. Run `make release-sealed-run-ready` when you need source ZIP and sidecar
   evidence sealed for release review. Its planner requires a current passing
   run-ready manifest plus current passing auto-promotion preseal evidence, and
   reports the minimal next action if either authority is missing, stale, or
   failing.
6. Run `make release-auto-promotion-ready` when unattended promotion must be
   evaluated. Its planner reuses current passing preflight, run, preseal, and
   sealed authority evidence, reports minimal next actions for missing or stale
   lower evidence, and then reuses the sealed operator summary diagnostic and
   current verified goal-runtime certificate evidence before
   writing the auto-promotion authority manifest.

`release-auto-promotion-ready` intentionally avoids rerunning full pytest,
rebuilding the package, or resealing evidence when current lower-stage evidence
already passes. Learning and auto-improve reports under `ops/reports/` are
diagnostic inputs for the final manifest; if they are stale, the planner records
the preflight or preseal refresh target rather than mutating canonical
lower-stage evidence during stage 3 readback.
Auto-improve `release_gate` promotion blockers remain visible as diagnostics at
stage 3, but lower release authority is decided by current run/sealed manifests;
independent learning, remediation, worktree, and clean-release blockers still
block unattended promotion.
Operator diagnostics at stage 3 keep `accepted_risk`, `gate_attention`, and
`learning_claim` counts separate. All three groups are strict-zero checks for
unattended promotion, but gate attention and learning-claim blockers are not
reported as accepted risk. Advisory lifecycle accepted risks that are allowed to
remain visible at preseal still count as accepted-risk diagnostics at Stage 3;
they must be cleared before unattended promotion is allowed. The non-sealed
`external_report_strict_unavailable` advisory is cleared only by the sealed
batch path that binds a materialized current distribution ZIP; post-seal
attestation and sealed rehearsal still provide the strict provenance proof.

`status=attention` is a condition label, not a gate decision. Reports that can
affect execution or promotion must also emit `gate_effect` from the shared
vocabulary: `none`, `advisory`, `claim_blocker`, `operator_review_required`,
`blocks_promotion`, or `blocks_execution`. Use `advisory` for visible
debt that does not block the next step, `claim_blocker` for evidence that blocks
a specific claim or readiness assertion without becoming the release authority
itself, `operator_review_required` when a human signoff or explicit
authorization is the gate, `blocks_promotion` for evidence that allows bounded
repair but cannot be promoted, and `blocks_execution` for evidence that prevents
starting a run. Legacy values such as `active`, `review_required`, `shadow`, and
`accepted_risk` are compatibility inputs only and must not be emitted by new
reports.

Currentness is also objective. Reuse or operator-facing `current` should come
from the live HEAD/source-fingerprint/domain checks owned by the relevant lane,
not from a report's self-declared `current` field alone.
Artifact freshness gate effects describe the scanned artifact's own evidentiary
surface, not release promotion by themselves. A source revision or source tree
fingerprint mismatch on a canonical `ops/reports/` payload is a `claim_blocker`:
that report cannot support current claims until its owner refreshes it. Release
promotion authority is evaluated by the release closeout and staged authority
surfaces, which separately distinguish release-owned freshness attention from
non-release-owned operational drift.
After a source-ready commit, use `make release-post-commit-finalize` before
claiming release evidence is aligned for that HEAD. Use
`make release-authority-settle` only when staged release authority should be
rewritten for unattended promotion. `make release-check-finalized` is retained
only as a compatibility alias for `release-check`; it is not a mutating
finalization target.

## Remote Governance

Remote-visible release governance is recorded in
`.github/release-governance.yml`. That file is the public-safe checklist for
branch protection/ruleset configuration: direct pushes to `main` are forbidden,
pull requests and required status checks are required, force-pushes and branch
deletions are disabled, and the required CI matrix mirrors the `CI` workflow
after its matrix `exclude` entries. The fast tier keeps Python 3.12, 3.13, and
3.14 coverage; heavier CI tiers are required on Python 3.12 unless the workflow
and governance matrix are deliberately expanded together. Singleton checks
include Windows release smoke, raw-registry cross-environment evidence,
supply-chain, CodeQL, and dependency review. The macOS profile of the
raw-registry matrix runs but is not required, because GitHub often has no runner
for it. The evidence bundle passes without its report and fails when the report
itself says so.
The release workflow also runs blocking `make public-check-all` before it
materializes the source ZIP, so the packaged public mirror receives one
selectorless exported-tree checkpoint in addition to the regular CI matrix.

Live GitHub drift evidence is an operator/full-vault lane, not a public CI or
release-promotion prerequisite. Create a sanitized JSON input with normalized
protected branch names, required check contexts, and branch-protection booleans,
then run:

```bash
make collaboration-governance GITHUB_GOVERNANCE_LIVE_INPUT=build/release/github-governance-live-input.json
make operator-evidence-closeout-current-or-refresh
```

The resulting `ops/reports/github-governance-live-drift.json` stores only
normalized counts, missing or mismatched required checks, input digest, status,
and redaction metadata. Do not retain raw ruleset dumps, tokens, actor payloads,
or private repository settings in that report. Keep the operator live input under
`build/release/`; `tmp/` is scratch space and cleanup targets may delete it. Use
`operator-evidence-closeout-current-or-refresh` after the operator evidence
writer so the default test-execution summary, generated index, artifact
freshness, the active matrix, and finality settle without rebuilding release
packages or rerunning release authority.
This lane uses stable JSONL artifact-freshness progress so long scans emit
heartbeat events without writing nondeterministic phase durations into the
canonical freshness report.

When GitHub repository rulesets are the authority instead of classic branch
protection, the live input may provide a sanitized `branch_rules` map. Keep only
the rule `type` values and non-secret parameters needed for the contract:

```json
{
  "branch_rules": {
    "main": [
      {"type": "deletion"},
      {"type": "non_fast_forward"},
      {"type": "required_linear_history"},
      {
        "type": "pull_request",
        "parameters": {"required_approving_review_count": 1}
      },
      {
        "type": "required_status_checks",
        "parameters": {
          "strict_required_status_checks_policy": true,
          "required_status_checks": [
            {"context": "fast / py3.12"}
          ]
        }
      }
    ]
  }
}
```

Working branches are pushed with `git push -u origin HEAD:<working-branch>`.
After push, attach the GitHub Actions workflow run and combined status check to
the pushed commit. Attachment service/configuration failures are recorded under
`remote_sync.workflow_attachment.workflow_attachment_error`; they do not rewrite
the push result or stop remote sync bookkeeping.

Release publication must leave remote-visible assets for the verified source
ZIP, evidence bundle, and release attestation. Offline verification replays the
staged authority checks with `make release-run-ready-check`,
`make release-sealed-run-ready-check`,
`make release-auto-promotion-ready-check`, and
`python -m ops.scripts.release.release_live_artifact_attestation verify`.

### Full-vault handoff for a release tag

1. In the full vault at the intended clean commit, use the staged release
   procedure to obtain current runnable and sealed manifests. Run
   `make release-handoff` from that vault root, or use
   `make -C <vault> release-handoff`. The command requires the working
   directory and `VAULT` to identify the same checkout. It checks the
   canonical ZIP, manifest and report paths before any evidence refresh.
   The target checks the full-vault lane, binds external reports, runs the clean
   provenance gate, creates a post-seal attestation and private audit pack,
   then rechecks both runnable and sealed manifests before packing. A
   refreshed smoke report can invalidate runnable evidence even if the ZIP
   still matches. In that case repeat the staged readiness steps before retrying.
   Resolve any failed gate before using the output. Only a successful invocation
   prints the handoff digest and path. An older file can survive a failed run.
2. Review `build/release/release-handoff-<commit>.zip` before sharing it.
   It contains only `live-source.zip` and `release-handoff.json`. The receipt
   records the commit, tree fingerprint, clean decisions and hashes of retained
   reports. Keep `build/release/private-audit-pack.zip`, original reports and
   the private post-seal and finality attestations in the full vault.
3. An authorized operator attaches the reviewed ZIP under that exact filename
   to the draft GitHub Release for the tag and records its lowercase SHA-256
   independently in the Actions repository variable `RELEASE_HANDOFF_SHA256`.
   Publication makes the asset public. The Make target performs no upload.
   The variable approves one file at a time. Retain the approved digest with
   the private record for retries and replace it for the next release.
4. Publish the prepared release to trigger verification. Publication makes
   the asset available before the hosted checks finish. For a manual retry,
   select the tag of an already published release. The workflow uses
   read-only access to repository contents. It cannot rely on access to
   [draft releases](https://docs.github.com/en/rest/releases/releases#list-releases).
   Branches, unpublished tags, missing assets and digest mismatches stop the
   workflow before the long test jobs start. The workflow leaves assets unchanged.

The ZIP writer limits the manifest to approved source roots. Both the ZIP
and the tree fingerprint exclude nested local tool state. The fingerprint
also tracks other potential inputs such as Python modules at the repository
root, so a change invalidates test evidence even when the file will never
ship. Release-specific exclusions still apply, including
`ops/script-output-surfaces.json`. The manifest also recognizes the two legacy
requirements files for older package replay. In a Git checkout the ZIP writer rejects
selected paths absent from HEAD, including staged additions. A Git-free extract
can recheck its manifest including the generated
`release-archive-self-description.json`. Packaging rejects an existing copy
of this metadata to prevent repackaging.

The hosted job verifies the receipt against `ops/schemas/release-handoff.schema.json`,
the selected Git commit and the checkout fingerprint. It checks the source ZIP
inventory and each source file against the checkout before building. The
`verified-evidence-bundle` artifact carries the receipt, its public audit
metadata and three JSON inputs for live verification. The receipt binds the
original private evidence by digest. Offline live verification uses
`closeout.json`, `batch.json` and `self_check.json` as the closeout, batch and
self-check arguments. Replaying the full authority gates requires the private
evidence retained at the matching commit.

### Build-once distribution verification

`verify-clean-release` consumes the verified source ZIP and evidence bundle,
extracts the source ZIP into a fresh directory, and builds the wheel and sdist
once. The build uses the exact `setuptools` and `wheel` versions installed from
`uv.lock` with `--no-isolation`. `SOURCE_DATE_EPOCH` comes from the verified Git
revision. The job has only read access to repository contents.

The live attestation binds both distributions by filename, byte size, SHA-256,
internal package name/version, source ZIP digest, source revision, and source-tree
fingerprint. The `verified-distributions` workflow artifact carries those exact
bytes to `release-artifacts`. That job verifies the downloaded distributions
against the attestation and workflow revision before producing supply-chain
artifacts and attesting the distributions. It does not rebuild them.

Workflow artifact uploads allow replacement on a retry of the same workflow
run. They remain workflow transport and do not publish assets to a GitHub Release
or a package index. The distribution policy above continues to apply to both
release events and manual dispatches.

## Auto-Promotion Closeout Runbook

Use this runbook when the goal is to prove unattended release promotion for the
current committed tree. The runbook is a repository operating contract, not a
Codex skill: the Make targets, schemas, and manifests are the authority.

Before starting:

- Confirm the intended source tree is committed. Do not let release tooling
  commit or push implicitly.
- Do not run `make auto-improve-goal-run` as part of release closeout unless the
  operator explicitly requests a runtime trial. Release authority normally reads
  existing goal/runtime diagnostics; it does not create new mechanism runs.
  If `auto-improve-readiness` recommends `make auto-improve-goal-run` while you
  are in this release closeout runbook, treat that as a separate evidence
  production path, not as the next release target. The release-owned blocker is
  still missing or stale verified goal-run/certificate evidence.
- Treat `ops/reports/`, `ops/operator/`, `build/release/`, `runs/`, and `tmp/`
  as generated evidence surfaces. Refresh them through Make/script targets, not
  by hand editing JSON.

Remediation backlog may auto-close historical `goal_status_*` echo blockers
when current release authority evidence proves the owning gate is clean, such as
artifact freshness, release closeout summary, or strict release evidence cohort.
Do not close `goal_status_self_improvement_loop_certificate_incomplete` this
way. When current blocked certificate evidence exists, remediation backlog may
defer the duplicate goal-status echo to the release auto-promotion final
certificate gate, where it remains a live blocker until a completed goal-runtime
run produces a verified `goal-runtime-certificate`.

Recommended closeout sequence:

If artifact freshness points at stale generated report payloads, refresh the
owning evidence lane first: use `make release-evidence-converge` for broad
release evidence convergence, or a narrower owner target when the stale report
family is known. Use `make release-authority-settle` after that only when the
staged authority sidecars themselves should be rewritten for unattended
promotion. For finality evidence itself, invoke
`make release-finality-resettle-current-or-refresh` once. That controller owns
the current-check, conditional refresh, and final current-check; do not replace
it with a manual sequence of report writers.

`ops/reports/learning-readiness-signoff.json` is the active operator acceptance
source for the learning-readiness blocker. Keep it canonical while the
acceptance is live, but fix source revision/tree drift with
`make learning-readiness-signoff-refresh`; use `make learning-readiness-signoff`
only when the operator is renewing or replacing the acceptance decision.

1. Run `make release-auto-promotion-preflight GOAL_RUN_ID=<goal-run-id>` for
   cheap blockers when a run id is known, or omit `GOAL_RUN_ID` to let the
   binding resolver infer it from verified current evidence. Stop here if the
   goal-run binding is unsafe, learning revalidation, remediation backlog,
   worktree, auto-improve readiness, or fast smoke currentness fails. Missing
   verified runtime certificate evidence is carried forward as a final
   promotion blocker instead of forcing a runtime trial inside release closeout.
2. Run `make release-auto-promotion-preseal`. Stop here if the clean cohort,
   clean-lane-blocking accepted-risk family, gate attention, source-tree coherence, or
   same-fingerprint evidence cohort fails. Do not move failure diagnosis into
   Stage 3. Preseal runs the safe cleanup lane before accepted-risk and
   gate-attention evidence is evaluated.
3. Require `make release-authority-finality-current-check` to pass, then run
   `make release-run-ready`. This is the expensive runnable authority stage and
   is the owner of full-suite test evidence for the current fingerprint.
4. Run `make release-sealed-run-ready` only after preseal passes. This creates
   the sealed package evidence and the sealed operator summary diagnostic for
   Stage 3 reuse.
5. Run `make release-auto-promotion-ready` as the final readback authority. It
   should reuse the current lower-stage evidence rather than rerunning tests,
   rebuilding the package, resealing, or creating runtime-trial evidence.
   If its planner reports release/clean-lane blocking accepted-risk counts or
   residual non-advisory gate attention, the verdict remains blocked and names
   the owning preseal or sealed-run target. The `release-authority-settle` tail
   runs only the read-only archive candidate gate, staged-authority checks, and
   post-commit verification before returning the original ready verdict.

Completion is proven only by
`build/release/release-auto-promotion-ready-manifest.json` with:

- `status=pass`
- `auto_promotion_status=allowed`
- `unattended_promotion_allowed=true`
- empty `blockers`
- current `goal-run-status` and verified `goal-runtime-certificate` evidence for
  the same selected run id
- source revision and source tree fingerprint matching the intended commit

Release authority is decided by v2 status axes, not the legacy top-level
`status` field. Consumers must read `release_authority_status`,
`machine_release_allowed`, and `sealed_release_status` as the primary
authority. The top-level `status=pass` remains a strict clean plus sealed
compatibility alias for old readers only; `status=pass` without
`release_authority_status=clean_pass` and `machine_release_allowed=true`
means `conditional_pass` with machine release blocked.

Source closeout and sealed-run evidence are separate authority axes. A source
closeout that remains unsealed or otherwise diagnostic does not, by itself,
invalidate a current sealed-run verdict for the bound source ZIP. Consumers
should show both authorities as-is instead of collapsing them into a synthetic
"inconsistent state" warning.

If a lower stage fails, fix the owning lower-stage evidence first. Stage 3 should
not compensate for stale run-ready evidence, stale sealed evidence, mixed
fingerprints, accepted risk, gate attention, or learning blockers.

## Evidence Boundaries

- `build/release/release-run-manifest.json` is runnable-only authority. It binds
  the current HEAD, source fingerprint, source ZIP, source-package smoke report,
  and executed steps. Its `step_duration_summary` records total runtime,
  slowest step, and grouped duration comparisons for test/public/smoke/
  source-package lanes. Each step row also records `summary_mode=reused|executed`.
  Composite steps are conservative: if any subwork executes, the top-level step
  is recorded as `executed`. Remote branch sync is recorded as diagnostic context, but
  it is not a run-ready blocker because this stage answers whether the current
  local commit is runnable.
- `build/release/release-sealed-run-manifest.json` is sealed package authority.
  It binds the run manifest, source ZIP digest, post-seal attestation, and
  sealed rehearsal check. Batch/external sidecar legacy statuses are not treated
  as auto-promotion verdicts. Preserved stale sidecars belong in archived or
  otherwise non-authoritative evidence surfaces, not in the active sealed
  authority set. A sealed sidecar cleanup is not complete until every active
  authoritative `build/release/*.json` entry is HEAD-aligned; failed validation
  requires rerunning the whole cleanup attempt.
- `build/release/operator-release-summary.json` is generated during sealed-run
  readiness for Stage 3 reuse. It remains diagnostic input and is not included in
  `release-sealed-run-manifest.json` as sealed package authority.
- `build/release/release-auto-promotion-ready-manifest.json` is unattended
  promotion authority. Operator summary, learning diagnostics, goal-run status,
  and goal-runtime certificate evidence are read here, not exposed as
  `payload_status` inside the run manifest.
- `build/release/release-auto-promotion-preflight.json` and
  `build/release/release-auto-promotion-preseal.json` are diagnostic bridges for
  auto-promotion intent. They keep Stage 3-only blockers visible before the
  expensive run-ready and sealing stages, but they are not standalone release
  authority. Preflight catches learning, remediation, and auto-improve blockers
  before run-ready; preseal additionally requires clean closeout, no
  clean-lane-blocking accepted-risk family, gate-attention clean,
  source-tree-coherence pass, and a strict same-fingerprint evidence cohort
  before sealing. Goal-runtime certificate blockers are preserved as final
  promotion blockers for Stage 3 instead of blocking bootstrap diagnostics.
  Advisory lifecycle backlog can remain visible at preseal without forcing
  another run-ready cycle.
- `build/release/release-*-plan.json` files are execution plans, not release
  authority. They decide which evidence can be reused and which minimal Make
  target should run next; the authority verdict still belongs to the staged
  manifests.
- `build/release/release-run-ready-plan.json` is the runnable-stage diagnostic
  plan. It may mention stale `ops/reports/` or `build/release/` artifacts, but
  it does not promote or certify them; it points to the smallest refresh/check
  target that should run before spending the full run-ready cycle. A passing
  status field alone is insufficient for reuse; the planner also validates the
  report schema, producer, currentness envelope, source identity, and relevant
  package/test semantics. The plan also exposes `summary_mode`, exact
  `next_targets`, `reason_codes`, and `duration_summary` so expensive gate
  refreshes are visible before the authoritative `release-run-ready` writer is
  run.
- `ops/reports/release-smoke-report.json` is local diagnostic evidence and is
  not a final release authority. `release-run-ready` refreshes or reuses the
  current full smoke report; preseal uses the current-check lane and fails fast
  if that evidence is missing or stale. Release archive construction rejects
  included source files whose filesystem mtime is more than 60 seconds in the
  future before writing a temporary ZIP, so clock-skewed inputs do not become
  misleading package metadata.
- `ops/reports/test-execution-summary.json` and
  `ops/reports/test-execution-summary-full.json` are reused by check lanes only
  when their `source_tree_fingerprint` still matches the current tree. Stale
  evidence goes through the current-or-refresh path documented in
  `docs/development.md`: current check, aggregate metadata reuse, then explicit
  refresh only when needed. `release-run-ready` emits the canonical full-suite
  summary while it runs the test stage, so preseal and auto-promotion checks
  should reuse that evidence by currentness check instead of rerunning the full
  suite. Self-declared currentness is only a diagnostic hint;
  HEAD/source-fingerprint/domain-currentness checks are the authority.
  `release-check` does not rerun the unit subset after this full-suite evidence
  is current. Post-commit finalization is stricter: it only accepts exact-current
  or same-tree revision-rebind evidence and never falls back to test execution.
  Both canonical test summaries must also pass the recorded toolchain eligibility
  check at source closeout, including the operator conditional lane. An
  unsupported version contract, missing, unavailable, legacy, or mismatched
  toolchain fingerprint blocks approval even when the saved test status is pass.
  A historical or otherwise diagnostic report can still be read; regenerate it
  before using it as release evidence. Full-suite coverage and nodeid/outcome
  consistency remain separate requirements. This persisted check does not start
  pytest or prove the currently installed dependencies match the recorded
  environment. Run the existing current-check/refresh paths in the managed
  locked environment described in [Development Workflow](development.md).
  The inexpensive `release-run-ready-plan` is a metadata preflight hint, not
  proof of actual reuse or release authority; the runnable stage verifies
  current evidence before it can grant that authority.
- Release workflow Phase 2 also runs `test-execution-summary-full` once in a
  dedicated unprivileged job, materializes
  `test-execution-summary-full-evidence.zip`, and passes only that ZIP to a
  minimal OIDC attestation job. The importer invokes `gh attestation verify`
  with the registry-owned exact repository and signer workflow, current source
  digest, and self-hosted-runner denial, then replays embedded schemas and
  revision/tree/command/toolchain/collection/JUnit bindings. Full-suite JUnit
  evidence records `llmwiki.subtests_passed` on every parent testcase; subset
  derivation requires those per-node counts whenever the suite aggregate
  reports subtests and rejects missing or inconsistent accounting. This remains
  additive diagnostic evidence: it is not consumed by `release-run-ready`,
  preseal, publish authority, or canonical summary promotion.
- `ops/reports/public-check-summary.json` proves the registry-default exported
  public tree contract; `ops/reports/public-check-summary-full.json` separately
  proves the selectorless full checkpoint used by `public-check-all`.
  `public-check-summary-current-check` and `release-run-ready` use only the
  default artifact, while `public-check-all-check` uses only the full artifact.
  Each caller reuses its report only when the same mode, source command, pytest
  selector, `source_tree_fingerprint`, local corpus policy dependency, and
  `input_fingerprints.public_check_config` still
  match; stale evidence must be refreshed by its matching writer. The config
  fingerprint binds the resolved public export directory and boundary, public
  Python identity, pytest flags, ruff/mypy targets, and runner timeout/heartbeat
  settings while excluding the temporary pytest summary cache path. Its inner
  `pytest_public` step runs
  `ops.scripts.test_execution_summary --suite public --reuse-if-current` inside
  the exported tree, reusing a temporary `test-execution-summary-public.json`
  cache instead of the repository canonical report path. After a refresh, the
  export-local summary is copied back into that cache and removed from the
  exported tree so the public surface stays clean. Refreshing
  `script-output-surfaces` alone does not invalidate this summary because the
  material output/fallback registry at `ops/script-output-surfaces.json` is
  outside the public export fingerprint authority; broader reruns come from
  downstream generated-artifact and finality repair bundles, not from
  `public-check-summary-current-check` itself.
- `ops/reports/release-closeout-finality-attestation.json` is diagnostic only;
  release authority is the staged `release-run`, `release-sealed-run`, and
  `release-auto-promotion-ready` manifests under `build/release/`. Finality uses
  one controller call:

  ```text
  release-finality-resettle-current-check
    -> conditional release-finality-resettle
    -> release-finality-resettle-current-check
  ```

  Invoke it as `make release-finality-resettle-current-or-refresh`. A passing
  first check performs no refresh. A failed first check refreshes sealed
  preflight and hands the tracked writer set to `release-closeout-fixed-point`;
  the wrapper then repeats the check once to prove the refreshed evidence is
  current. The diagnostic classifier explains a failed check but does not drive
  another writer loop. A failed post-refresh check reports the owning cause,
  including an invalid writer graph, an undeclared tracked write, or an external
  source change after evidence generation; it does not recommend invoking the
  same controller again.

  The fixed-point v2 policy is an acyclic writer graph. Policy loading rejects
  cycles, duplicate producers, unknown dependencies, and non-topological order.
  Its topological writer order is:

  ```text
  auto-improve-readiness-worktree-guard
    -> artifact-freshness
    -> external-report-action-matrix
    -> generated-artifact-index-body-current-or-refresh
    -> auto-improve-readiness-report-body-current-or-refresh
    -> release-closeout-summary-report
    -> learning-readiness-signoff-revalidation
    -> release-evidence-cohort
    -> release-evidence-dashboard-report
    -> release-lane-summary
    -> release-clean-blocker-ledger
    -> release-closeout-batch-manifest-promote
    -> release-evidence-closeout-self-check
    -> operator-release-summary-terminal
  ```

  A fixed-point execution runs each selected writer exactly once. An initial
  target selects that writer and its downstream closure; it does not create an
  iteration. Expensive prerequisites declared by selected writers run once
  before the writer pass, and an undeclared write to another tracked artifact
  fails the execution. The terminal operator writer first removes staging files,
  then writes `ops/operator/operator-release-summary.json` from the final batch
  manifest and self-check. Callers must not append a standalone operator-summary
  write after terminal finality.

  Every tracked artifact declares one binding mode; authority does not fall back
  to a generic semantic digest:

  - `content` binds logical JSON content while excluding `generated_at`,
    `source_revision`, `currentness.checked_at`, and artifact-kind-declared clock
    fields.
  - `revision` uses the same normalized JSON binding but retains
    `source_revision`, so HEAD identity remains authoritative while clock-only
    rewrites are reusable.
  - `raw` binds the exact serialized bytes. Terminal components use this when
    byte-for-byte identity is required.

  Canonical promotion must use the mode required by the artifact kind; missing
  or conflicting authority modes fail instead of silently selecting a weaker
  comparison. Release manifest owner checks and supply-chain provenance checks
  retain exact revision authority, while distribution archives, sealed
  sidecars, and observed signature bundles retain raw byte authority.

  `release-closeout-fixed-point` promotes its v2 single-execution report and
  invokes `release-closeout-finality-attestation` as the terminal canonical
  report writer. The attestation binds the fixed-point report, batch manifest,
  closeout self-check, and external-report manifest as raw components, and binds
  every fixed-point tracked artifact through its declared mode. Verification is
  write-free and rejects component-byte drift or tracked binding drift. It does
  not run a second raw comparison for content- or revision-bound tracked reports;
  the declared binding mode is the sole currentness authority. No canonical
  report writer may run after the attestation within that closeout execution.
- `ops/reports/` and `ops/operator/` are preserved locally and ignored by Git.
  If older branches still track entries under those paths, remove them from the
  index with `git rm --cached` while leaving the local files on disk.
- `external-reports/` remains private local-only input. Root reports must be
  reflected in lifecycle summaries before release; the reference manifest and
  archived reports are retained outside Git/source-release authority.
  `external-report-reference-manifest-settle` writes the current root reference
  set once; added and removed paths are transition diagnostics, not a reason to
  run the same writer a second time.
  In a full vault, `external-reports/report-line-action-digests.json` binds each
  reviewed narrative report path to its content SHA and exact actionable-line
  digests. Exact mappings, explicit unresolved digests, and operator-context
  exclusions are authoritative for intake; report-wide catalog regex matches
  remain advisory and cannot establish archive coverage. The action matrix
  exposes intake status plus candidate, covered, and unresolved counts. A
  missing, stale, invalid, or unresolved intake keeps the report active. Public
  tests must exercise this contract with sanitized synthetic lines rather than
  copying local report prose.
  `ops/reports/external-report-action-matrix.json` separates action lifecycle
  as `resolved`, `historically_true`, `superseded`, or `currently_valid`.
  It also summarizes currently valid actions by source-action availability,
  artifact-freshness backlog, and release/operator authority needs so the next
  lane is visible without reading every action row.
  The matrix fingerprints and evaluates only evidence observable before its
  fixed-point graph position. Later index, readiness, closeout, and release
  authority inputs are listed in each action's `deferred_evidence_paths` and
  represented as `readback_pending`; their later verification must not rewrite
  matrix semantics or its input fingerprints.
  Open or planned observations
  are not generated-only backlog: register them in
  `ops/observation-closeout-registry.json` before invoking the finality
  controller. Observations created after finality are only appropriate for
  closed statuses with resolution evidence. Do not mark an open follow-up
  `wontfix` merely to avoid the tracked registry
  update, and do not mutate tracked source while treating the existing finality
  attestation as current.
  Before a root report is moved to archive, require a per-report absorption
  check: intake status, candidate/covered/unresolved counts, exact matched action
  IDs, evidence status, lifecycle, unresolved line digests, and any operator-only
  rationale must be recorded in private/local evidence. Open task observations
  for archive reconciliation keep related broad actions `currently_valid`, so
  archive recommendations cannot rely only on active-report count or implemented
  totals. Generated-artifact index
  `reason` text is display-only for this decision; use structured
  `matched_action_ids`, `unresolved_action_ids`, `unresolved_action_count`,
  `superseded_by`, and matrix `status_reason_details` as the reconciliation
  evidence. Archive-reconciliation observations with `status: automated` keep
  their mapped actions partial until they include `resolution_evidence` entries
  such as `source:...`, `test:...`, `artifact:...`, `digest:...`, or `make:...`.
  Broad action themes such as hotspot refactor backlog, supply-chain external
  verification, governance, and source-package binding use action-specific
  completion predicates, so surface presence or backlog capture is not treated
  as full absorption.
  Historical claims such as an older stale report count must not be rendered as
  current state; use the regenerated action matrix and artifact-freshness
  summary for live counts. If current, source-bound artifact-freshness evidence
  is missing, stale, invalid, or source-mismatched, the action matrix reports
  `canonical_artifact_freshness_state.evidence_status` and leaves count fields
  unavailable instead of falling back to older fixed counts; refresh the
  `artifact-freshness` owner target to restore live counts. Excluded stale
  canonical reports need an explicit non-canonical marker, and preserved stale
  payloads need a preservation reason.
  `stale_routing` remains diagnostic classification. It can identify the owning
  evidence family, but it is not a convergence algorithm and must not be used to
  replay a cyclic report sequence. Finish source and derived-surface edits, run
  the focused owner validation, and commit the source-ready change before
  producing revision-bound canonical evidence. Use an owning evidence target
  when a non-finality report is missing; use the one-call finality controller for
  fixed-point/finality currentness. Goal runtime status and certificate evidence
  remain run-owned and require an explicit run ID rather than a generic freshness
  writer.

  After `release-closeout-finality-verify` passes, do not mutate freshness,
  supply-chain, matrix, index, archive, or other tracked reports inside the same
  closeout execution. `make supply-chain-artifacts-cached` enforces this boundary:
  current finality blocks the writer unless `ALLOW_FINALITY_INVALIDATION=1` is
  explicitly set. That override begins a new closeout execution whose finality is
  owned by `make release-finality-resettle-current-or-refresh`.
- `build/release/` holds materialized distribution ZIPs, sidecar audit evidence,
  and the release-run manifest.
- `tmp/` holds scratch checks and candidate files that must not become authority.

## Supply Chain

Supply-chain evidence is opt-in unless a release profile requires it:

```bash
make supply-chain-provenance
make supply-chain-check
make sbom-readiness-check
make openvex-draft-cached
```

CycloneDX, SPDX, OpenVEX, in-toto/SLSA, and Sigstore outputs share the
repo-native artifact model so dependency and public-export coverage can be
audited consistently.

`sigstore-bundle` defaults to local integrity evidence. That is useful for
readiness diagnostics, but it is not external bundle verification. To close the
external Sigstore evidence lane, provide an observed bundle reference:

```bash
make sigstore-bundle SIGSTORE_BUNDLE_REF=tmp/sigstore.bundle
make operator-evidence-closeout-current-or-refresh
```

`verified-external-bundle` requires a non-empty bundle reference, passing local
subject checks, a parseable Sigstore bundle JSON payload, and bundle structure
that carries verification material plus signed content. A placeholder file or a
bundle with failing checks remains non-pass as
`external-bundle-verification-failed`; leave the lane operator-pending until the
publish/release environment has produced an observed bundle.
The active matrix distinguishes local supply-chain artifact refresh from
external bundle verification: source-identity drift routes to the freshness
owner lane, while `supply_chain_external_verification` remains operator-pending
until `SIGSTORE_BUNDLE_REF=<bundle>` points at an observed bundle.

Canonical dependency evidence is `pyproject.toml` plus `uv.lock`, replayed with
the canonical-index `make uv-lock-check` gate and frozen `uv export`
locked-requirements installs in CI and `make dev-install`. `make dev-install`
uses `DEV_INSTALL_INDEX_URL` for local install replay; it defaults to the
canonical index but can be overridden without changing the `uv-lock-check`
authority. Root
`requirements.txt` and `requirements-dev.txt` are retired from the
source and public-export surfaces; if an older report or fixture still mentions
them, treat them only as optional compatibility/provenance inputs.
