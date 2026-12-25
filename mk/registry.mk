RAW_REGISTRY_OUT ?= ops/raw-registry.json
MANIFEST_OUT ?= ops/manifest.json
RAW_REGISTRY_PREFLIGHT_OUT ?= ops/reports/raw-registry-preflight-report.json
RAW_REGISTRY_PREFLIGHT_REPRODUCIBILITY_OUT ?= ops/reports/raw-registry-preflight-reproducibility.json
RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_OUT ?= ops/reports/raw-registry-cross-environment-matrix.json
RAW_REGISTRY_PREFLIGHT_CHECK_OUT ?= tmp/raw-registry-preflight-report-check.json
RAW_REGISTRY_PREFLIGHT_REPRODUCIBILITY_CHECK_OUT ?= tmp/raw-registry-preflight-reproducibility-check.json
RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_CHECK_OUT ?= tmp/raw-registry-cross-environment-matrix-check.json
RAW_REGISTRY_EXPORT_CHECK_OUT ?= tmp/raw-registry-export-check.json
RAW_REGISTRY_SHARD_POLICY_SYNC_OUT ?= tmp/raw-registry-shard-policy-sync-report.json
RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_LINUX_OUT ?= ops/reports/raw-registry-cross-environment-matrix-linux-c-utf8.json
RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_WINDOWS_OUT ?= ops/reports/raw-registry-cross-environment-matrix-windows-utf8.json
RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_MACOS_OUT ?= ops/reports/raw-registry-cross-environment-matrix-macos-utf8.json
RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_OUT ?= ops/reports/raw-registry-cross-environment-evidence-bundle.json
RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_STAGING_OUT ?= tmp/raw-registry-cross-environment-evidence-bundle.candidate.json
RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_DIAGNOSTIC_OUT ?= tmp/raw-registry-cross-environment-evidence-bundle-check.json
# The matrix of the batch to check. It has no default, so that a run cannot report
# on an old batch by accident.
RAW_INTAKE_ABSORPTION_MATRIX ?=
REQUIRE_RAW_INTAKE_ABSORPTION_MATRIX = @if [ -z "$(strip $(RAW_INTAKE_ABSORPTION_MATRIX))" ]; then echo "RAW_INTAKE_ABSORPTION_MATRIX is required: give the absorption matrix of the batch to check, e.g. make $@ RAW_INTAKE_ABSORPTION_MATRIX=runs/<run-id>/absorption/<matrix>.json" >&2; exit 2; fi
RAW_INTAKE_ROUTE_PROPOSAL_OUT ?= tmp/raw-intake-route-proposal-report.json
RAW_INTAKE_SOURCE_QUALITY_OUT ?= tmp/raw-intake-source-quality-report.json
RAW_INTAKE_SEED_SOURCE_HINTS_OUT ?= tmp/raw-intake-seed-source-hints-report.json
RAW_INTAKE_ABSORPTION_CLOSEOUT_OUT ?= tmp/raw-intake-absorption-closeout-report.json

.PHONY: registry-preflight registry-preflight-check raw-registry-cross-environment-matrix raw-registry-cross-environment-profile-matrices raw-registry-cross-environment-evidence-bundle raw-registry-cross-environment-evidence-bundle-check raw-registry-shard-policy-sync-check raw-registry-shard-policy-sync-write raw-intake-route-proposal raw-intake-source-quality raw-intake-seed-source-hints raw-intake-seed-source-hints-write raw-intake-absorption-closeout raw-registry-export raw-registry-export-check manifest sanitize-runs

registry-preflight:
	$(PYTHON) -m ops.scripts.raw_registry_preflight --vault "$(VAULT)" --out "$(RAW_REGISTRY_PREFLIGHT_OUT)" --reproducibility-out "$(RAW_REGISTRY_PREFLIGHT_REPRODUCIBILITY_OUT)"
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_OUT)" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_OUT)" --require-live

registry-preflight-check:
	$(PYTHON) -m ops.scripts.raw_registry_preflight --vault "$(VAULT)" --out "$(RAW_REGISTRY_PREFLIGHT_CHECK_OUT)" --reproducibility-out "$(RAW_REGISTRY_PREFLIGHT_REPRODUCIBILITY_CHECK_OUT)"
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_CHECK_OUT)" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_CHECK_OUT)" --require-live
	$(MAKE) raw-registry-export-check

raw-registry-cross-environment-matrix:
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_OUT)" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_OUT)"

raw-registry-cross-environment-profile-matrices:
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_OUT)" --profile linux-c-utf8 --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_LINUX_OUT)"
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_OUT)" --profile windows-utf8 --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_WINDOWS_OUT)"
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_matrix --vault "$(VAULT)" --stored-report "$(RAW_REGISTRY_PREFLIGHT_OUT)" --profile macos-utf8 --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_MATRIX_MACOS_OUT)"

raw-registry-cross-environment-evidence-bundle: raw-registry-cross-environment-profile-matrices
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_evidence_bundle --vault "$(VAULT)" --reports-dir "ops/reports" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_STAGING_OUT)"
	$(PYTHON) -m ops.scripts.canonical_artifact_promote --vault "$(VAULT)" --candidate "$(RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_STAGING_OUT)" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_OUT)" --schema ops/schemas/raw-registry-cross-environment-evidence-bundle.schema.json --expected-artifact-kind raw_registry_cross_environment_evidence_bundle --expected-producer ops.scripts.raw_registry_cross_environment_evidence_bundle

raw-registry-cross-environment-evidence-bundle-check:
	$(PYTHON) -m ops.scripts.raw_registry_cross_environment_evidence_bundle --vault "$(VAULT)" --reports-dir "ops/reports" --out "$(RAW_REGISTRY_CROSS_ENVIRONMENT_EVIDENCE_BUNDLE_DIAGNOSTIC_OUT)"

raw-registry-shard-policy-sync-check:
	$(PYTHON) -m ops.scripts.registry.raw_registry_shard_policy_sync --vault "$(VAULT)" --out "$(RAW_REGISTRY_SHARD_POLICY_SYNC_OUT)"

raw-registry-shard-policy-sync-write:
	$(PYTHON) -m ops.scripts.registry.raw_registry_shard_policy_sync --vault "$(VAULT)" --out "$(RAW_REGISTRY_SHARD_POLICY_SYNC_OUT)" --write

raw-intake-route-proposal:
	$(REQUIRE_RAW_INTAKE_ABSORPTION_MATRIX)
	$(PYTHON) -m ops.scripts.raw_intake_route_proposal --vault "$(VAULT)" --matrix "$(RAW_INTAKE_ABSORPTION_MATRIX)" --out "$(RAW_INTAKE_ROUTE_PROPOSAL_OUT)"

raw-intake-source-quality:
	$(REQUIRE_RAW_INTAKE_ABSORPTION_MATRIX)
	$(PYTHON) -m ops.scripts.raw_intake_source_quality --vault "$(VAULT)" --matrix "$(RAW_INTAKE_ABSORPTION_MATRIX)" --out "$(RAW_INTAKE_SOURCE_QUALITY_OUT)" --fail-on-fail

raw-intake-seed-source-hints:
	$(PYTHON) -m ops.scripts.registry.raw_intake_seed_source_hints --vault "$(VAULT)" --out "$(RAW_INTAKE_SEED_SOURCE_HINTS_OUT)" --fail-on-missing

raw-intake-seed-source-hints-write:
	$(PYTHON) -m ops.scripts.registry.raw_intake_seed_source_hints --vault "$(VAULT)" --out "$(RAW_INTAKE_SEED_SOURCE_HINTS_OUT)" --write

raw-intake-absorption-closeout:
	$(REQUIRE_RAW_INTAKE_ABSORPTION_MATRIX)
	$(PYTHON) -m ops.scripts.raw_intake_route_proposal --vault "$(VAULT)" --matrix "$(RAW_INTAKE_ABSORPTION_MATRIX)" --out "$(RAW_INTAKE_ABSORPTION_CLOSEOUT_OUT)" --mode absorption_closeout --fail-on-fail
raw-registry-export:
	$(PYTHON) -m ops.scripts.raw_registry_export --vault "$(VAULT)" --out "$(RAW_REGISTRY_OUT)"

raw-registry-export-check:
	$(PYTHON) -m ops.scripts.raw_registry_export --vault "$(VAULT)" --out "$(RAW_REGISTRY_OUT)" --check --check-out "$(RAW_REGISTRY_EXPORT_CHECK_OUT)"

manifest:
	$(PYTHON) -m ops.scripts.wiki_manifest --vault "$(VAULT)" --out "$(MANIFEST_OUT)"

sanitize-runs:
	$(PYTHON) -m ops.scripts.sanitize_run_artifacts --vault "$(VAULT)"
