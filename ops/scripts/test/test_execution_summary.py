#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from ops.scripts.test.test_execution_aggregate_runtime import AggregateRequest

if __package__ in (None, ""):  # pragma: no cover - direct script fallback
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from ops.scripts.core.artifact_envelope_runtime import (
    UNKNOWN_LOCAL_CORPUS_POLICY,
    artifact_input_fingerprints,
    local_corpus_policy_is_current,
    merge_local_corpus_policy_dependencies,
)
from ops.scripts.core.artifact_freshness_runtime import (
    build_canonical_report_envelope,
)
from ops.scripts.core.artifact_io_runtime import (
    SchemaBackedReportWriteRequest,
    write_schema_backed_report,
)
from ops.scripts.core.command_runtime import (
    CommandHeartbeat,
    TimedProcessResult,
    run_with_timeout,
)
from ops.scripts.core.output_runtime import display_path, sanitize_report_text
from ops.scripts.core.policy_runtime import (
    load_policy,
    report_path,
    resolve_policy_path,
)
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_constants_runtime import (
    TEST_EXECUTION_SUMMARY_SCHEMA_PATH,
)
from ops.scripts.core.source_revision_runtime import resolve_source_revision
from ops.scripts.core.source_tree_fingerprint_runtime import (
    release_source_tree_fingerprint,
)
from ops.scripts.test.test_execution_command_runtime import (
    DEFAULT_COLLECT_TIMEOUT_SECONDS,
    CollectedInputs,
    UnsupportedSessionProbe,
    build_execution_environment,
    classify_interpreter_path,
    classify_status,
    collect_pytest_ids,
    collection_semantic_command_text as _collection_semantic_command_text,
    display_command as _display_command,
    execute_test_command,
    observe_execution_inputs,
    ordered_nodeid_digest,
    parse_pytest_counts,
    probe_collected_inputs,
    pytest_launcher,
    pytest_selection_identity,
    recorded_collection_fingerprints,
    recorded_toolchain_fingerprint,
    semantic_command,
    semantic_command_text as _semantic_command_text,
    tail_text as _tail_text,
    toolchain_fingerprint as _toolchain_fingerprint,
)
from ops.scripts.test.test_execution_derivation_runtime import (
    build_collection_manifest,
    canonical_json_sha256,
    collection_manifest_bytes_match,
    derive_subset_summary,
    load_collection_manifest_digest,
    parse_junit_testcases,
    rebind_collection_manifest_reference,
    subset_summary_parity,
    summary_junit_prefix,
    validate_collection_manifest_payload,
    validate_collection_manifest_schema,
    validate_full_suite_evidence_bindings,
    verify_execution_nodeids,
    write_collection_manifest,
)
from ops.scripts.test.test_execution_deselection_runtime import (
    deselection_lifecycle as _deselection_lifecycle,
    load_deselection_policy as _load_deselection_policy,
    load_deselection_policy_payload as _load_deselection_policy_payload,
    parse_utc_timestamp as _parse_utc_timestamp,
    pytest_stdout_deselected_count as _pytest_stdout_deselected_count,
    structured_deselected_tests,
)
from ops.scripts.test.test_execution_evidence_runtime import (
    evidence_artifact_consistency as _evidence_artifact_consistency,
    execution_evidence_failures,
    failed_nodeids as _failed_nodeids,
    junit_artifact_identity,
    nodeid_outcome_consistency as _nodeid_outcome_consistency,
    sha256_file as _sha256_file,
    write_execution_log,
    write_failed_nodeids_artifact,
)
from ops.scripts.test.test_execution_reuse_runtime import (
    REUSE_MISMATCH_CODES,
    REUSE_MISMATCH_COMMAND_IDENTITY,
    REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
    REUSE_MISMATCH_MISSING_SUMMARY,
    REUSE_MISMATCH_SOURCE_REVISION,
    REUSE_MISMATCH_SOURCE_TREE,
    ReuseCurrentnessRequest,
    reuse_currentness_diagnostics_from_state,
    reuse_preflight_diagnostics,
)
from ops.scripts.test.test_execution_selection_runtime import (
    FULL_SUITE_COMMAND,
    FULL_SUITE_SCOPES,
    FULL_SUITE_SHARD_PREFIX,
    RELEASE_BUILDER_FULL_SCOPES,
    REPORT_CONTRACT_SUMMARY_SUITE,
    apply_toolchain_contract_to_coverage as _apply_toolchain_contract_to_coverage,
    pytest_args as _pytest_args,
    pytest_collect_modifiers as _pytest_collect_modifiers,
    pytest_collection_filter_args as _pytest_collection_filter_args,
    pytest_deselected_nodeids as _pytest_deselected_nodeids,
    pytest_selector_args as _pytest_selector_args,
    suite_coverage as _suite_coverage,
    suite_scope_for_key as _suite_scope_for_key,
    without_full_suite_coverage,
)

_REUSE_COMPAT_EXPORTS = (
    REUSE_MISMATCH_CODES,
    REUSE_MISMATCH_COMMAND_IDENTITY,
    REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
    REUSE_MISMATCH_MISSING_SUMMARY,
    REUSE_MISMATCH_SOURCE_REVISION,
    REUSE_MISMATCH_SOURCE_TREE,
    reuse_currentness_diagnostics_from_state,
)
_COMMAND_COMPAT_EXPORTS = (
    classify_interpreter_path,
    classify_status,
    parse_pytest_counts,
    semantic_command,
)
_SELECTION_COMPAT_EXPORTS = (
    FULL_SUITE_COMMAND,
    FULL_SUITE_SCOPES,
    FULL_SUITE_SHARD_PREFIX,
    RELEASE_BUILDER_FULL_SCOPES,
    REPORT_CONTRACT_SUMMARY_SUITE,
    _apply_toolchain_contract_to_coverage,
    _pytest_args,
    _pytest_collection_filter_args,
    _pytest_collect_modifiers,
    _pytest_deselected_nodeids,
    _pytest_selector_args,
    _suite_coverage,
    _suite_scope_for_key,
)
_DESELECTION_COMPAT_EXPORTS = (
    _deselection_lifecycle,
    _load_deselection_policy,
    _load_deselection_policy_payload,
    _parse_utc_timestamp,
    _pytest_stdout_deselected_count,
    structured_deselected_tests,
)


DEFAULT_OUT = "ops/reports/test-execution-summary.json"
PRODUCER = "ops.scripts.test_execution_summary"
DEFAULT_TIMEOUT_SECONDS = 5400
DEFAULT_SHARD_DIR = "ops/reports/test-execution-summary-shards"
DEFAULT_FULL_SUITE_SHARD_DIR = "ops/reports/test-execution-summary-full-shards"


@dataclass(frozen=True)
class TestExecutionReportRequest:
    command: list[str]
    result: TimedProcessResult
    duration_ms: int
    suite: str
    policy_path: str | None = None
    context: RuntimeContext | None = None
    collect_nodeids: bool = False
    collect_nodeid_digest: dict[str, Any] | None = None
    evidence_artifacts: list[dict[str, Any]] | None = None
    deselection_policy_path: str | None = None
    # None means the caller supplied an outcome without observing collection.
    executed_inputs: CollectedInputs | None = None
    recorded_counts: dict[str, int] | None = None
    collect_timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS


@dataclass(frozen=True)
class TestExecutionObservations:
    counts: dict[str, int]
    target_paths: list[str]
    collection_fingerprints: dict[str, str]
    probe_blocker: str
    test_target_fingerprints: list[dict[str, str]]
    deselected_tests: list[dict[str, Any]]
    deselection_lifecycle: dict[str, Any]
    pytest_marker_deselected_count: int
    policy_deselected_count: int
    collect_nodeid_digest: dict[str, Any]
    nodeid_outcome_consistency: dict[str, Any]
    evidence_artifacts: list[dict[str, Any]]
    evidence_artifact_consistency: dict[str, Any]
    execution_environment: dict[str, Any]
    coverage: dict[str, Any]
    status: str


@dataclass(frozen=True)
class TestExecutionRenderInputs:
    vault: Path
    request: TestExecutionReportRequest
    policy: dict[str, Any]
    resolved_policy_path: Path
    generated_at: str
    observations: TestExecutionObservations


def _target_fingerprints(vault: Path, files: dict[str, str]) -> list[dict[str, str]]:
    # Consumers reopen these paths. Display normalization can alias distinct files.
    root = vault.resolve()
    targets = []
    for path, digest in files.items():
        collected = root / path
        target = collected.relative_to(root) if collected.is_relative_to(root) else collected
        targets.append({"path": target.as_posix(), "sha256": digest})
    return sorted(targets, key=lambda item: item["path"])


def execution_environment_and_targets(
    vault: Path, command: list[str], *, timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS, collect_inputs: bool = True,
) -> tuple[dict[str, Any], list[dict[str, str]], dict[str, str]]:
    environment, collected = observe_execution_inputs(vault, command, timeout_seconds=timeout_seconds, collect_inputs=collect_inputs)
    if collected is not None:
        return environment, _target_fingerprints(vault, collected.files), collected.fingerprints
    # An unavailable collection cannot authenticate a pass. Keep literal files for diagnostics.
    paths = (vault / selector.split("::", 1)[0] for selector in _pytest_selector_args(command))
    files = {str(path): _sha256_file(path) for path in paths if path.is_file()}
    return environment, _target_fingerprints(vault, files), {}


def resolve_pytest_target_paths(vault: Path, command: list[str]) -> list[str]:
    return [item["path"] for item in execution_environment_and_targets(vault, command)[1]]


def _test_policy_dependency(
    vault: Path, fingerprints: dict[str, str], digest: dict[str, Any] | None,
) -> str:
    dependencies: list[dict[str, Any]] = [{"input_fingerprints": fingerprints}]
    if digest and (
        "local_corpus_policy" in digest or any(key.startswith("manifest_") for key in digest)
    ):
        dependencies.append({
            "input_fingerprints": {
                "local_corpus_policy": digest.get("local_corpus_policy", UNKNOWN_LOCAL_CORPUS_POLICY),
            },
        })
    dependency = merge_local_corpus_policy_dependencies(vault, dependencies)
    if dependency == UNKNOWN_LOCAL_CORPUS_POLICY:
        raise ValueError("collection local corpus policy drift or missing binding; reload the manifest")
    return dependency


def _capture_test_policy_inputs(
    vault: Path, policy_path: str | None, digest: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Snapshot effective-policy inputs using the canonical envelope rules."""
    fingerprints = artifact_input_fingerprints(
        vault, resolved_policy_path=resolve_policy_path(vault, policy_path),
        schema_path=TEST_EXECUTION_SUMMARY_SCHEMA_PATH,
    )
    inputs = {
        key: value for key, value in fingerprints.items()
        if key in {"policy", "custom_policy_path"}
    }
    inputs["local_corpus_policy"] = _test_policy_dependency(vault, fingerprints, digest)
    if not local_corpus_policy_is_current(vault, {"input_fingerprints": inputs}):
        raise ValueError("local corpus policy drift before test execution")
    return inputs


def _validate_test_policy_inputs(
    vault: Path, before: dict[str, str], after: dict[str, str], *, operation: str,
) -> None:
    observed = {**after, "local_corpus_policy": _test_policy_dependency(vault, after, None)}
    if (
        any(observed.get(key) != value for key, value in before.items())
        or not local_corpus_policy_is_current(vault, {"input_fingerprints": before})
    ):
        raise ValueError(f"policy changed during {operation}; rerun with stable policy inputs")


def collect_pytest_nodeid_digest(
    vault: Path,
    command: list[str],
    *,
    timeout_seconds: int,
    collection_manifest_out: str | None = None,
    suite: str = "pytest",
    policy_path: str | None = None,
    context: RuntimeContext | None = None,
    deselected_tests: list[dict[str, Any]] | None = None,
    deselection_lifecycle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    policy_inputs = _capture_test_policy_inputs(vault, policy_path)
    launcher = pytest_launcher(command)
    if not launcher:
        raise ValueError("node ID collection requires a pytest console script or python [options] -m pytest")
    environment = build_execution_environment(vault, command, timeout_seconds=timeout_seconds)
    collect_command = [*launcher, "--collect-only", *command[len(launcher):]]
    if not environment["pytest_options_sha256"]:
        return {"status": "failed", "command": _display_command(vault, collect_command), "nodeid_count": 0,
                "sha256": "", "reason": "cannot verify pytest launcher for collection"}
    started_at = time.monotonic()
    try:
        result, collected = collect_pytest_ids(vault, collect_command, timeout_seconds=timeout_seconds)
    except UnsupportedSessionProbe as exc:
        return {"status": "failed", "command": _display_command(vault, collect_command), "nodeid_count": 0,
                "sha256": "", "reason": str(exc)}

    elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))
    command_text = _display_command(vault, collect_command)
    if result.returncode != 0 or result.timed_out or collected is None:
        return {
            "status": "failed",
            "command": command_text,
            "nodeid_count": 0,
            "sha256": "",
            "reason": result.termination_reason if result.returncode or result.timed_out else "missing collection observation",
            "duration_ms": elapsed_ms,
        }
    targets = _target_fingerprints(vault, collected.files)
    collected.bind_environment(environment)
    collection_toolchain = _toolchain_fingerprint(environment)
    nodeids = collected.nodeids
    digest = {
        "status": "collected",
        "toolchain_fingerprint": collection_toolchain,
        "test_targets_sha256": canonical_json_sha256(targets),
        "command": command_text,
        "nodeid_count": len(nodeids),
        "sha256": collected.nodeids_sha256,
        "ordered_nodeids_sha256": ordered_nodeid_digest(nodeids),
        "reason": "",
        "duration_ms": elapsed_ms,
        "local_corpus_policy": policy_inputs["local_corpus_policy"],
    }
    if marks_digest := collected.outcome_marks_sha256:
        digest["outcome_marks_sha256"] = marks_digest
    if plugin_digest := collected.plugins_digest:
        digest["collection_plugins_digest"] = plugin_digest
    if collection_manifest_out:
        final_environment, final_inputs = observe_execution_inputs(vault, command, timeout_seconds=timeout_seconds,
                                                        collect_inputs=True)
        if collection_toolchain != _toolchain_fingerprint(final_environment):
            raise ValueError("pytest launcher changed during collection; regenerate the manifest")
        if final_inputs != collected:
            raise ValueError("selected pytest inputs changed during collection; regenerate the manifest")
        manifest = build_collection_manifest(
            vault,
            suite=suite,
            semantic_command=_collection_semantic_command_text(vault, command),
            toolchain_fingerprint=collection_toolchain,
            selection_identity=pytest_selection_identity(command),
            test_target_fingerprints=targets,
            nodeids=nodeids,
            outcome_marks=collected.outcome_marks,
            selection_kind=(
                "selector_subset"
                if environment["configured_selection"] or not _suite_coverage(suite="full", command=command)["represents_full_suite"]
                else "full_suite"
            ),
            policy_path=policy_path,
            context=context,
            deselected_tests=list(deselected_tests or []),
            deselection_lifecycle=dict(deselection_lifecycle or {}),
        )
        _validate_test_policy_inputs(
            vault, policy_inputs, manifest["input_fingerprints"], operation="collection",
        )
        if plugin_digest:
            manifest["input_fingerprints"]["collection_plugins"] = plugin_digest
        digest.update(write_collection_manifest(vault, manifest, collection_manifest_out))
    return digest


_BUILD_REPORT_KWARGS = {
    "command",
    "result",
    "duration_ms",
    "suite",
    "policy_path",
    "context",
    "collect_nodeids",
    "collect_nodeid_digest",
    "evidence_artifacts",
    "deselection_policy_path",
    "collect_timeout_seconds",
}


def _optional_text(value: object) -> str | None:
    return None if value is None else str(value)


def _test_execution_report_request(
    request: TestExecutionReportRequest | None,
    legacy_kwargs: dict[str, Any],
) -> TestExecutionReportRequest:
    if request is not None:
        if legacy_kwargs:
            names = ", ".join(sorted(legacy_kwargs))
            raise TypeError(f"build_report request cannot be combined with legacy keyword arguments: {names}")
        if not isinstance(request, TestExecutionReportRequest):
            raise TypeError("build_report request must be a TestExecutionReportRequest")
        return request

    missing = {"command", "result", "duration_ms", "suite"} - set(legacy_kwargs)
    extra = set(legacy_kwargs) - _BUILD_REPORT_KWARGS
    if missing or extra:
        parts: list[str] = []
        if missing:
            parts.append(f"missing required keyword arguments: {', '.join(sorted(missing))}")
        if extra:
            parts.append(f"unexpected keyword arguments: {', '.join(sorted(extra))}")
        raise TypeError("; ".join(parts))

    result = legacy_kwargs["result"]
    context = legacy_kwargs.get("context")
    if not isinstance(result, TimedProcessResult):
        raise TypeError("build_report result must be a TimedProcessResult")
    if context is not None and not isinstance(context, RuntimeContext):
        raise TypeError("build_report context must be a RuntimeContext")

    return TestExecutionReportRequest(
        command=[str(item) for item in legacy_kwargs["command"]],
        result=result,
        duration_ms=int(legacy_kwargs["duration_ms"]),
        suite=str(legacy_kwargs["suite"]),
        policy_path=_optional_text(legacy_kwargs.get("policy_path")),
        context=context,
        collect_timeout_seconds=int(legacy_kwargs.get("collect_timeout_seconds", DEFAULT_COLLECT_TIMEOUT_SECONDS)),
        collect_nodeids=bool(legacy_kwargs.get("collect_nodeids", False)),
        collect_nodeid_digest=legacy_kwargs.get("collect_nodeid_digest"),
        evidence_artifacts=legacy_kwargs.get("evidence_artifacts"),
        deselection_policy_path=_optional_text(legacy_kwargs.get("deselection_policy_path")),
    )


def _default_collect_nodeid_digest() -> dict[str, Any]:
    return {
        "status": "skipped",
        "command": "",
        "nodeid_count": 0,
        "sha256": "",
        "reason": "collect-nodeids was not requested",
    }


def _collect_only_duration_ms(collect_nodeid_digest: dict[str, Any]) -> int:
    try:
        return max(0, int(collect_nodeid_digest.get("duration_ms", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _duration_telemetry(request: TestExecutionReportRequest, observations: TestExecutionObservations) -> dict[str, Any]:
    collect_only_duration_ms = _collect_only_duration_ms(observations.collect_nodeid_digest)
    command_duration_ms = max(0, int(request.duration_ms))
    return {
        "command_duration_ms": command_duration_ms,
        "collect_only_duration_ms": collect_only_duration_ms,
        "total_wall_time_ms": command_duration_ms + collect_only_duration_ms,
        "total_wall_time_source": "command_plus_collect_only",
    }


def _test_execution_observations(
    vault: Path,
    request: TestExecutionReportRequest,
    *,
    generated_at: str,
) -> TestExecutionObservations:
    counts = (
        dict(request.recorded_counts) if request.recorded_counts is not None
        else parse_pytest_counts(request.result.stdout, request.result.stderr)
    )
    probe_blocker = ""
    if request.executed_inputs is None:
        if request.result.returncode and pytest_launcher(request.command):
            probe_blocker = "pytest terminated without a final collection observation"
        execution_environment, test_target_fingerprints, collection_fingerprints = execution_environment_and_targets(
            vault, request.command, timeout_seconds=request.collect_timeout_seconds, collect_inputs=request.result.returncode == 0,
        )
    else:
        execution_environment = build_execution_environment(vault, request.command, timeout_seconds=request.collect_timeout_seconds)
        request.executed_inputs.bind_environment(execution_environment)
        test_target_fingerprints = _target_fingerprints(vault, request.executed_inputs.files)
        collection_fingerprints = request.executed_inputs.fingerprints
        changes = request.executed_inputs.configuration_changes or {}
        probe_blocker = request.executed_inputs.execution_blocker or changes.get("unverifiable") or changes.get("worker_unverifiable", "")
        if (not probe_blocker and request.result.returncode == 0 and execution_environment["pytest_options_sha256"]
                and not execution_environment["cache_dependent_selection"]):
            # A run can create new test files or enable a plugin. Verify the selection
            # that a subsequent invocation would use before publishing a reusable pass.
            try:
                current = probe_collected_inputs(vault, request.command, request.collect_timeout_seconds)
            except UnsupportedSessionProbe as exc:
                probe_blocker = str(exc)
            else:
                if current != request.executed_inputs:
                    raise ValueError("pytest collection inputs changed during the test command")
        elif any(not Path(path).is_file() or _sha256_file(Path(path)) != digest
                 for path, digest in request.executed_inputs.files.items()):
            raise ValueError("selected pytest targets changed during the test command")
    target_paths = [item["path"] for item in test_target_fingerprints]
    deselected_tests = structured_deselected_tests(
        request.command,
        vault=vault,
        deselection_policy_path=request.deselection_policy_path,
    )
    deselection_lifecycle = _deselection_lifecycle(
        deselected_tests,
        generated_at=generated_at,
        policy_payload=_load_deselection_policy_payload(vault, request.deselection_policy_path),
    )
    policy_deselected_count = len(deselected_tests)
    pytest_marker_deselected_count = max(
        0,
        _pytest_stdout_deselected_count(request.result.stdout) - policy_deselected_count,
    )
    collect_nodeid_digest = request.collect_nodeid_digest
    if collect_nodeid_digest is None:
        collect_nodeid_digest = _default_collect_nodeid_digest()
    nodeid_outcome_consistency = _nodeid_outcome_consistency(counts, collect_nodeid_digest)
    if not collection_manifest_bytes_match(vault, collect_nodeid_digest):
        nodeid_outcome_consistency.update(status="fail", reason="collection manifest missing or changed")
    evidence_artifacts = list(request.evidence_artifacts or [])
    evidence_artifact_consistency = _evidence_artifact_consistency(
        vault,
        counts=counts,
        evidence_artifacts=evidence_artifacts,
    )
    coverage = _apply_toolchain_contract_to_coverage(
        _suite_coverage(suite=request.suite, command=request.command),
        execution_environment,
    )
    if probe_blocker and coverage["represents_full_suite"]:
        coverage = without_full_suite_coverage(coverage, probe_blocker)
    if coverage["represents_full_suite"] and execution_environment.get("configured_selection"):
        coverage = without_full_suite_coverage(coverage, "configured pytest options limit full-suite evidence")
    if (coverage["represents_full_suite"] and nodeid_outcome_consistency["status"] == "pass"
            and collect_nodeid_digest.get("manifest_path")):
        for artifact in evidence_artifacts:
            if artifact.get("kind") == "junit_xml":
                try:
                    verify_execution_nodeids(
                        vault, collect_nodeid_digest, artifact, junit_prefix=execution_environment["junit_prefix"],
                        legacy_bracket_paths=execution_environment["junit_legacy_bracket_paths"],
                    )
                except (OSError, ValueError) as exc:
                    nodeid_outcome_consistency.update(status="fail", reason=str(exc))
                    break
    if (nodeid_outcome_consistency["status"] == "pass"
            and collect_nodeid_digest.get("outcome_marks_sha256") != collection_fingerprints.get("pytest_outcome_marks")):
        nodeid_outcome_consistency.update(status="fail", reason="collected pytest outcome marks differ from execution")
    expected_order = collect_nodeid_digest.get("ordered_nodeids_sha256")
    if expected_order and nodeid_outcome_consistency["status"] == "pass" and expected_order != collection_fingerprints.get("pytest_nodeids"):
        nodeid_outcome_consistency.update(status="fail", reason="executed pytest node ID order differs from collection")
    if (request.executed_inputs is not None and nodeid_outcome_consistency["status"] == "pass"
            and request.executed_inputs.nodeids_sha256 != collect_nodeid_digest.get("sha256")):
        nodeid_outcome_consistency.update(status="fail", reason="executed pytest node IDs differ from collection")
    failures = execution_evidence_failures(collect_nodeid_digest, nodeid_outcome_consistency, evidence_artifact_consistency)
    status = classify_status(request.result, counts)
    if failures or (pytest_marker_deselected_count and coverage["represents_full_suite"]):
        reason = "; ".join(failures) if failures else "pytest reported deselected tests"
        coverage = without_full_suite_coverage(coverage, reason)
    if failures and status == "pass":
        status = "fail"
    return TestExecutionObservations(
        counts=counts,
        target_paths=target_paths,
        collection_fingerprints=collection_fingerprints,
        probe_blocker=probe_blocker,
        test_target_fingerprints=test_target_fingerprints,
        deselected_tests=deselected_tests,
        deselection_lifecycle=deselection_lifecycle,
        pytest_marker_deselected_count=pytest_marker_deselected_count,
        policy_deselected_count=policy_deselected_count,
        collect_nodeid_digest=collect_nodeid_digest,
        nodeid_outcome_consistency=nodeid_outcome_consistency,
        evidence_artifacts=evidence_artifacts,
        evidence_artifact_consistency=evidence_artifact_consistency,
        execution_environment=execution_environment,
        coverage=coverage,
        status=status,
    )


def _test_execution_source_command(vault: Path, request: TestExecutionReportRequest) -> str:
    collect_option = " --collect-nodeids" if request.collect_nodeids else ""
    base = f"python -m ops.scripts.test_execution_summary --vault . --suite {request.suite}{collect_option}"
    if request.deselection_policy_path:
        return (
            f"{base} --deselection-policy {shlex.quote(request.deselection_policy_path)} -- "
            f"{_display_command(vault, request.command)}"
        )
    return f"{base} -- {_display_command(vault, request.command)}"


def _test_execution_file_inputs(request: TestExecutionReportRequest) -> dict[str, str] | None:
    if not request.deselection_policy_path:
        return None
    return {"deselection_policy": request.deselection_policy_path}


def _test_execution_text_inputs(
    vault: Path,
    request: TestExecutionReportRequest,
    observations: TestExecutionObservations,
) -> dict[str, str]:
    return {
        "wrapped_command": _display_command(vault, request.command),
        "pytest_selection": pytest_selection_identity(request.command),
        "suite": request.suite,
        "suite_coverage": json.dumps(observations.coverage, sort_keys=True, separators=(",", ":")),
        "deselected_tests": json.dumps(
            observations.deselected_tests,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "deselection_lifecycle": json.dumps(
            observations.deselection_lifecycle,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "nodeid_outcome_consistency": json.dumps(
            observations.nodeid_outcome_consistency,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "evidence_artifacts": json.dumps(
            observations.evidence_artifacts,
            sort_keys=True,
            separators=(",", ":"),
        ),
        "evidence_artifact_consistency": json.dumps(
            observations.evidence_artifact_consistency,
            sort_keys=True,
            separators=(",", ":"),
        ),
    }


def _render_test_execution_summary(inputs: TestExecutionRenderInputs) -> dict[str, Any]:
    vault = inputs.vault
    request = inputs.request
    observations = inputs.observations
    envelope = build_canonical_report_envelope(
        vault,
        generated_at=inputs.generated_at,
        artifact_kind="test_execution_summary",
        producer=PRODUCER,
        source_command=_test_execution_source_command(vault, request),
        resolved_policy_path=inputs.resolved_policy_path,
        schema_path=TEST_EXECUTION_SUMMARY_SCHEMA_PATH,
        source_paths=[
            "ops/scripts/test/test_execution_summary.py",
            "ops/scripts/core/command_runtime.py",
        ],
        text_inputs=_test_execution_text_inputs(vault, request, observations),
        file_inputs=_test_execution_file_inputs(request),
        path_group_inputs={"test_targets": observations.target_paths} if observations.target_paths else None,
    )
    envelope["input_fingerprints"].update(observations.collection_fingerprints)
    envelope["input_fingerprints"]["local_corpus_policy"] = _test_policy_dependency(
        vault, envelope["input_fingerprints"], observations.collect_nodeid_digest,
    )
    return {
        **envelope,
        "vault": report_path(vault, vault),
        "policy": {
            "path": report_path(vault, inputs.resolved_policy_path),
            "version": inputs.policy.get("version"),
        },
        "suite": request.suite,
        **observations.coverage,
        "status": observations.status,
        "command": _display_command(vault, request.command),
        "semantic_command": _semantic_command_text(vault, request.command),
        "toolchain_fingerprint": "unavailable" if observations.probe_blocker else _toolchain_fingerprint(observations.execution_environment),
        "returncode": request.result.returncode,
        "timed_out": request.result.timed_out,
        "timeout_seconds": request.result.timeout_seconds,
        "termination_reason": request.result.termination_reason,
        "duration_ms": request.duration_ms,
        "duration_telemetry": _duration_telemetry(request, observations),
        "counts": observations.counts,
        "execution_environment": observations.execution_environment,
        "test_target_fingerprints": observations.test_target_fingerprints,
        "deselected_tests": observations.deselected_tests,
        "deselection_lifecycle": observations.deselection_lifecycle,
        "pytest_marker_deselected_count": observations.pytest_marker_deselected_count,
        "policy_deselected_count": observations.policy_deselected_count,
        "pytest_collect_nodeid_digest": observations.collect_nodeid_digest,
        "nodeid_outcome_consistency": observations.nodeid_outcome_consistency,
        "evidence_artifacts": observations.evidence_artifacts,
        "evidence_artifact_consistency": observations.evidence_artifact_consistency,
        "stdout_tail": sanitize_report_text(vault, _tail_text(request.result.stdout)),
        "stderr_tail": sanitize_report_text(vault, _tail_text(request.result.stderr)),
        "release_contract_diagnosis": _build_release_contract_diagnosis(
            suite=request.suite,
            status=observations.status,
            command=_display_command(vault, request.command),
            duration_ms=request.duration_ms,
            generated_at=inputs.generated_at,
            deselection_lifecycle=observations.deselection_lifecycle,
            evidence_failures=execution_evidence_failures(
                observations.collect_nodeid_digest, observations.nodeid_outcome_consistency,
                observations.evidence_artifact_consistency,
            ),
        ),
    }


def build_report(
    vault: Path,
    request: TestExecutionReportRequest | None = None,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    request = _test_execution_report_request(request, legacy_kwargs)
    policy, resolved_policy_path = load_policy(vault, request.policy_path)
    runtime_context = request.context or RuntimeContext.from_policy(policy)
    generated_at = runtime_context.isoformat_z()
    observations = _test_execution_observations(
        vault,
        request,
        generated_at=generated_at,
    )
    return _render_test_execution_summary(
        TestExecutionRenderInputs(
            vault=vault,
            request=request,
            policy=policy,
            resolved_policy_path=resolved_policy_path,
            generated_at=generated_at,
            observations=observations,
        )
    )


def _build_release_contract_diagnosis(
    *,
    suite: str,
    status: str,
    command: str,
    duration_ms: int,
    generated_at: str,
    deselection_lifecycle: dict[str, Any],
    evidence_failures: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build release contract diagnosis entries for this test execution."""
    diagnosis: list[dict[str, Any]] = []

    # Pytest contract summary (the actual executed suite)
    lane = "clean" if status == "pass" else "blocked"
    blocker_conditions: list[str] = []
    if evidence_failures:
        blocker_conditions.append("execution_evidence_invalid")
    elif status == "fail":
        blocker_conditions.append("pytest_suite_failed")
    if deselection_lifecycle.get("status") != "pass":
        blocker_conditions.append("deselection_lifecycle_not_pass")

    diagnosis.append(
        {
            "name": "pytest_contract_summary",
            "status": "clean_pass" if status == "pass" else "blocked",
            "lane": lane,
            "command": command,
            "duration_seconds": round(duration_ms / 1000, 2),
            "checked_at": generated_at,
            "blocker_conditions": blocker_conditions,
            "accepted_risk_family": None,
            "risk_acceptance_ref": None,
            "reason": "; ".join(evidence_failures or []),
        }
    )

    # Static checks (ruff, mypy) are executed via `make static` in the
    # release-evidence-closeout recipe. They do not run inside this pytest
    # wrapper, so they are recorded as externally executed.
    diagnosis.append(
        {
            "name": "static_checks",
            "status": "not_run",
            "lane": "blocked",
            "command": "make static",
            "duration_seconds": None,
            "checked_at": None,
            "blocker_conditions": ["external_static_evidence_not_captured_by_summary"],
            "accepted_risk_family": None,
            "risk_acceptance_ref": None,
            "reason": "not executed inside this pytest summary; use release-builder evidence before treating static checks as covered",
        }
    )

    return diagnosis


def _unavailable_reuse_diagnostics(vault: Path, load_error: str) -> dict[str, Any]:
    return {
        "reusable": False,
        "result_reusable": False,
        "reason": REUSE_MISMATCH_MISSING_SUMMARY,
        "load_error": load_error,
        "current_source_revision": resolve_source_revision(vault).revision,
        "observed_source_revision": "",
        "current_source_tree_fingerprint": release_source_tree_fingerprint(vault),
        "observed_source_tree_fingerprint": "",
        "executable_path_differs_only": False,
        "checks": {"artifact_kind": False, "status": False},
    }


def reuse_currentness_diagnostics(
    existing: dict[str, Any],
    *,
    vault: Path,
    command: list[str],
    suite: str,
    collect_nodeids: bool,
    collect_nodeid_digest: dict[str, Any] | None,
    deselection_policy_path: str | None = None,
    collect_timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    semantic = _semantic_command_text(vault, command)
    rejection = reuse_preflight_diagnostics(
        vault, existing, suite=suite, current_semantic_command=semantic, collect_nodeids=collect_nodeids,
    )
    if rejection is not None:
        return rejection
    current_deselected_tests = structured_deselected_tests(
        command,
        vault=vault,
        deselection_policy_path=deselection_policy_path,
    )
    policy_metadata = existing.get("policy", {})
    policy_path = policy_metadata.get("path") if isinstance(policy_metadata, dict) else None
    try:
        policy, _ = load_policy(vault, str(policy_path) if policy_path else None)
    except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
        # An unavailable input invalidates optional cached evidence. The normal
        # execution path still loads and validates the requested policy.
        diagnostics = _unavailable_reuse_diagnostics(vault, type(exc).__name__)
        diagnostics["checks"] = {"policy": False}
        return diagnostics
    generated_at = RuntimeContext.from_policy(policy).isoformat_z()
    current_lifecycle = _deselection_lifecycle(
        current_deselected_tests,
        generated_at=generated_at,
        policy_payload=_load_deselection_policy_payload(vault, deselection_policy_path),
    )
    current_execution_environment, current_target_fingerprints, collection_fingerprints = execution_environment_and_targets(
        vault, command, timeout_seconds=collect_timeout_seconds,
    )
    digest = collect_nodeid_digest or existing.get("pytest_collect_nodeid_digest", {})
    return reuse_currentness_diagnostics_from_state(
        ReuseCurrentnessRequest(
            existing=existing,
            suite=suite,
            current_source_revision=resolve_source_revision(vault).revision,
            current_source_tree_fingerprint=release_source_tree_fingerprint(vault),
            current_semantic_command=_semantic_command_text(vault, command),
            current_toolchain_fingerprint=_toolchain_fingerprint(current_execution_environment),
            cache_dependent_selection=current_execution_environment["cache_dependent_selection"],
            current_display_command=_display_command(vault, command),
            current_target_fingerprints=current_target_fingerprints,
            current_collection_fingerprints=collection_fingerprints,
            current_deselected_tests=current_deselected_tests,
            current_deselection_lifecycle=current_lifecycle,
            collect_nodeids=collect_nodeids,
            collect_nodeid_digest=collect_nodeid_digest,
            local_corpus_policy_current=local_corpus_policy_is_current(vault, existing),
            evidence_artifacts_current=collection_manifest_bytes_match(vault, digest) and _evidence_artifact_consistency(
                vault, counts=existing.get("counts", {}),
                evidence_artifacts=existing.get("evidence_artifacts", []),
            )["status"] != "fail",
        )
    )


class _UnavailableReuseSource(ValueError):
    pass


@contextmanager
def _stable_reuse_source(vault: Path, path: Path) -> Iterator[dict[str, Any]]:
    from ops.scripts.test.test_execution_aggregate_runtime import read_summary_snapshot

    try:
        existing, sha256 = read_summary_snapshot(vault, path)
    except (OSError, ValueError) as exc:
        raise _UnavailableReuseSource(type(exc).__name__) from exc
    yield existing
    # Both diagnostics and report construction can run pytest collection hooks.
    try:
        current_sha256 = _sha256_file(path)
    except OSError as exc:
        raise _UnavailableReuseSource(type(exc).__name__) from exc
    if current_sha256 != sha256:
        raise _UnavailableReuseSource("summary bytes changed during collection")


def reusable_summary_diagnostics_for_path(
    vault: Path,
    path_value: str | Path,
    *,
    command: list[str],
    suite: str,
    collect_nodeids: bool,
    collect_nodeid_digest: dict[str, Any] | None,
    deselection_policy_path: str | None = None,
    collect_timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    path = vault / path_value
    try:
        with _stable_reuse_source(vault, path) as existing:
            diagnostics = reuse_currentness_diagnostics(
                existing, vault=vault, command=command, suite=suite, collect_nodeids=collect_nodeids,
                collect_nodeid_digest=collect_nodeid_digest, deselection_policy_path=deselection_policy_path,
                collect_timeout_seconds=collect_timeout_seconds,
            )
    except _UnavailableReuseSource as exc:
        diagnostics = _unavailable_reuse_diagnostics(vault, str(exc))
    return {**diagnostics, "path": report_path(vault, path)}


def reusable_summary_is_current(
    existing: dict[str, Any],
    *,
    vault: Path,
    command: list[str],
    suite: str,
    collect_nodeids: bool,
    collect_nodeid_digest: dict[str, Any] | None,
    deselection_policy_path: str | None = None,
) -> bool:
    return bool(
        reuse_currentness_diagnostics(
            existing,
            vault=vault,
            command=command,
            suite=suite,
            collect_nodeids=collect_nodeids,
            collect_nodeid_digest=collect_nodeid_digest,
            deselection_policy_path=deselection_policy_path,
        )["reusable"]
    )


def build_reused_report(
    vault: Path,
    *,
    existing: dict[str, Any],
    command: list[str],
    suite: str,
    policy_path: str | None = None,
    context: RuntimeContext | None = None,
    collect_nodeids: bool = False,
    collect_nodeid_digest: dict[str, Any] | None = None,
    deselection_policy_path: str | None = None,
    collect_timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    result = TimedProcessResult(
        args=[str(item) for item in command],
        returncode=0,
        stdout=str(existing.get("stdout_tail", "")),
        stderr=str(existing.get("stderr_tail", "")),
        timed_out=False,
        timeout_seconds=int(existing.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS) or DEFAULT_TIMEOUT_SECONDS),
        termination_reason="reused_current_summary",
    )
    report = build_report(
        vault,
        TestExecutionReportRequest(
            command=command, result=result,
            duration_ms=int(existing.get("duration_ms", 0) or 0), suite=suite,
            policy_path=policy_path, context=context, collect_nodeids=collect_nodeids,
            collect_nodeid_digest=collect_nodeid_digest or dict(existing.get("pytest_collect_nodeid_digest", {})),
            evidence_artifacts=[item for item in existing.get("evidence_artifacts", []) if isinstance(item, dict)],
            deselection_policy_path=deselection_policy_path,
            collect_timeout_seconds=collect_timeout_seconds,
            recorded_counts=dict(existing.get("counts", {})),
        ),
    )
    if report["source_tree_fingerprint"] != existing["source_tree_fingerprint"]:
        raise ValueError("reused summary source tree differs from the tested tree")
    if report["execution_environment"]["cache_dependent_selection"]:
        raise ValueError("pytest cache-dependent selection requires fresh execution")
    if recorded_toolchain_fingerprint(existing) != report["toolchain_fingerprint"]:
        raise ValueError("reused summary pytest launcher fingerprint mismatch")
    if report["test_target_fingerprints"] != existing["test_target_fingerprints"]:
        raise ValueError("reused summary pytest target fingerprint mismatch")
    if recorded_collection_fingerprints(report) != recorded_collection_fingerprints(existing):
        raise ValueError("reused summary pytest node IDs or outcome marks changed")
    dependency = merge_local_corpus_policy_dependencies(vault, [report, existing])
    if dependency == UNKNOWN_LOCAL_CORPUS_POLICY:
        raise ValueError("reused summary local corpus policy drift or missing binding")
    report["input_fingerprints"]["local_corpus_policy"] = dependency
    report["termination_reason"] = "reused_current_summary"
    report["stdout_tail"] = str(existing.get("stdout_tail", ""))
    report["stderr_tail"] = str(existing.get("stderr_tail", ""))
    report["summary_mode"] = "reused"
    report["reused_from"] = str(existing.get("generated_at", ""))
    return report


def _load_summary(vault: Path, path_value: str | Path) -> dict[str, Any]:
    from ops.scripts.test.test_execution_aggregate_runtime import (
        load_test_execution_summary,
    )

    return load_test_execution_summary(vault, path_value)


def reusable_aggregate_summary_diagnostics(
    vault: Path,
    path_value: str | Path,
    *,
    suite: str,
    expected_toolchain: str | None = None,
    request: AggregateRequest | None = None,
    shard_paths: list[str] | None = None,
    command: list[str] | None = None,
    timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    from ops.scripts.test.test_execution_aggregate_runtime import (
        reusable_aggregate_summary_diagnostics as _diagnostics,
    )

    return _diagnostics(vault, path_value, suite=suite, expected_toolchain=expected_toolchain, request=request,
                        shard_paths=shard_paths, command=command, timeout_seconds=timeout_seconds)


def _summary_shard_paths(vault: Path, aggregate_from: list[str], aggregate_dir: str | None) -> list[str]:
    from ops.scripts.test.test_execution_aggregate_runtime import summary_shard_paths

    return summary_shard_paths(vault, aggregate_from, DEFAULT_SHARD_DIR if aggregate_dir is None else aggregate_dir)


def build_aggregate_report(
    vault: Path,
    *,
    shard_paths: list[str],
    suite: str,
    policy_path: str | None = None,
    context: RuntimeContext | None = None,
) -> dict[str, Any]:
    from ops.scripts.test.test_execution_aggregate_runtime import (
        build_aggregate_report as _build_aggregate_report,
    )

    return _build_aggregate_report(
        vault,
        shard_paths=shard_paths,
        suite=suite,
        policy_path=policy_path,
        context=context,
    )


def write_report(vault: Path, report: dict[str, Any], out_path: str | None) -> Path:
    return write_schema_backed_report(
        SchemaBackedReportWriteRequest(
            vault=vault,
            payload=report,
            schema_path=TEST_EXECUTION_SUMMARY_SCHEMA_PATH,
            out_path=out_path,
            default_relative_path=DEFAULT_OUT,
            context="test execution summary schema validation failed",
        )
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a test command and write a schema-backed execution summary")
    parser.add_argument("--vault", default=".")
    parser.add_argument("--policy", default="ops/policies/wiki-maintainer-policy.yaml")
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--suite", default="pytest")
    parser.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    parser.add_argument(
        "--heartbeat-interval-seconds",
        type=int,
        default=0,
        help="Emit stderr progress heartbeats while the wrapped test command is quiet; 0 disables.",
    )
    parser.add_argument(
        "--heartbeat-label",
        default="",
        help="Optional shard or lane label included in heartbeat lines.",
    )
    parser.add_argument("--collect-nodeids", action="store_true")
    parser.add_argument("--collect-timeout-seconds", type=int, default=DEFAULT_COLLECT_TIMEOUT_SECONDS)
    parser.add_argument("--collection-manifest")
    parser.add_argument("--collection-only", action="store_true")
    parser.add_argument("--validate-full-suite-sidecars", action="store_true")
    parser.add_argument("--derive-subset-from-full", action="store_true")
    parser.add_argument("--full-summary")
    parser.add_argument("--full-collection-manifest")
    parser.add_argument("--selection-manifest")
    parser.add_argument("--parity-direct-summary")
    parser.add_argument("--junit-xml-path")
    parser.add_argument("--execution-log-out")
    parser.add_argument("--failed-nodeids-out")
    parser.add_argument("--deselection-policy")
    parser.add_argument("--aggregate", action="store_true")
    parser.add_argument("--aggregate-dir")
    parser.add_argument("--aggregate-collection-out", help="When publishing an aggregate with a single collection manifest, write its copy here.")
    parser.add_argument("--aggregate-from", action="append", default=[])
    parser.add_argument("--reuse-if-current", action="store_true")
    parser.add_argument("--reuse-from")
    parser.add_argument(
        "--refresh-revision-if-same-tree",
        action="store_true",
        help=(
            "Rewrite passing evidence from the same source tree, command, "
            "and toolchain with the current source_revision instead of rerunning pytest."
        ),
    )
    parser.add_argument(
        "--reuse-only",
        action="store_true",
        help=(
            "With --reuse-if-current, verify existing evidence and fail when stale. "
            "Runs with collection-time plugins repeat collection to verify their fingerprint."
        ),
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if args.heartbeat_interval_seconds < 0:
        parser.error("--heartbeat-interval-seconds must be >= 0")
    if (
        not args.command
        and not args.aggregate
        and not args.aggregate_from
        and not args.derive_subset_from_full
        and not args.validate_full_suite_sidecars
    ):
        parser.error("test command required for non-aggregate summaries; pass -- <command>")
    if args.derive_subset_from_full and not all(
        (args.full_summary, args.junit_xml_path, args.full_collection_manifest, args.selection_manifest)
    ):
        parser.error(
            "--derive-subset-from-full requires --full-summary, --junit-xml-path, "
            "--full-collection-manifest, and --selection-manifest"
        )
    if args.validate_full_suite_sidecars and not all(
        (args.full_summary, args.junit_xml_path, args.full_collection_manifest)
    ):
        parser.error(
            "--validate-full-suite-sidecars requires --full-summary, "
            "--junit-xml-path, and --full-collection-manifest"
        )
    return args


def _write_and_print_report(vault: Path, report: dict[str, Any], out_path: str | None) -> None:
    destination = write_report(vault, report, out_path)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"\nwritten_to={display_path(vault, destination)}")


def _run_aggregate_cli(vault: Path, args: argparse.Namespace) -> int:
    from ops.scripts.test.test_execution_aggregate_runtime import (
        aggregate_reuse_preflight,
        requested_aggregate_inputs,
    )

    if args.reuse_only:
        rejection = aggregate_reuse_preflight(vault, args.reuse_from or args.out, suite=args.suite)
        if rejection is not None:
            print(json.dumps({"summary_mode": "aggregate", "reuse_diagnostics": rejection}, ensure_ascii=False, indent=2))
            return 1

    # Collection can run project hooks. Finish it before reading the tree,
    # enumerating shards, or validating any artifacts that those hooks can change.
    request = None
    if args.reuse_if_current or args.command:
        request = requested_aggregate_inputs(vault, args.command, args.suite, timeout_seconds=args.collect_timeout_seconds)
    shard_paths = None
    if args.aggregate_from or args.aggregate_dir is not None:
        shard_paths = _summary_shard_paths(vault, args.aggregate_from, args.aggregate_dir)
    if args.reuse_if_current:
        diagnostics = reusable_aggregate_summary_diagnostics(
            vault, args.reuse_from or args.out, shard_paths=shard_paths, suite=args.suite, request=request,
        )
        if diagnostics["reusable"]:
            print(json.dumps({"summary_mode": "reused", **diagnostics}, ensure_ascii=False, indent=2))
            return 0
        if args.refresh_revision_if_same_tree and diagnostics.get("result_reusable"):
            shard_paths = diagnostics["shard_paths"]
        else:
            print(json.dumps({"summary_mode": "aggregate", "reuse_diagnostics": diagnostics}, ensure_ascii=False, indent=2))
            if args.reuse_only:
                return 1
    if shard_paths is None:
        shard_paths = _summary_shard_paths(vault, [], None)
    if not shard_paths:
        print(f"no test execution summary shards found under {DEFAULT_SHARD_DIR if args.aggregate_dir is None else args.aggregate_dir}", file=sys.stderr)
        return 1
    try:
        report = build_aggregate_report(vault, shard_paths=shard_paths, suite=args.suite, policy_path=args.policy)
    except (OSError, ValueError) as exc:
        print(f"cannot aggregate shard evidence: {exc}", file=sys.stderr)
        return 1
    if request is not None:
        checks = request.checks(report)
        if not all(checks.values()):
            print("aggregate shard request mismatch:", ", ".join(k for k in checks if not checks[k]), file=sys.stderr)
            return 1
    digest = report.get("pytest_collect_nodeid_digest")
    if (
        (args.refresh_revision_if_same_tree or args.aggregate_collection_out)
        and report["status"] == "pass"
        and isinstance(digest, dict)
        and digest.get("manifest_path")
    ):
        if not args.refresh_revision_if_same_tree and digest["source_revision"] != report["source_revision"]:
            print("publishing a stale manifest requires a same-tree revision refresh", file=sys.stderr)
            return 1
        try:
            report["pytest_collect_nodeid_digest"] = rebind_collection_manifest_reference(vault, digest, args.aggregate_collection_out)
        except (OSError, ValueError) as exc:
            print(f"cannot publish aggregate collection manifest: {exc}", file=sys.stderr)
            return 1
    _write_and_print_report(vault, report, args.out)
    return 0 if report["status"] == "pass" else 1


def _collect_nodeid_digest_for_args(vault: Path, args: argparse.Namespace) -> dict[str, Any] | None:
    if not args.collect_nodeids:
        return None
    if args.collection_manifest and not args.collection_only:
        try:
            return load_collection_manifest_digest(
                vault, args.collection_manifest, expected_suite=args.suite,
                expected_semantic_command=_collection_semantic_command_text(vault, args.command),
            )
        except (OSError, ValueError):
            if args.reuse_only:
                return None
            raise
    if args.reuse_only:
        return None  # The candidate supplies its recorded digest.
    policy, _ = load_policy(vault, args.policy)
    runtime_context = RuntimeContext.from_policy(policy)
    generated_at = runtime_context.isoformat_z()
    deselected_tests = structured_deselected_tests(
        args.command,
        vault=vault,
        deselection_policy_path=args.deselection_policy,
    )
    deselection_lifecycle = _deselection_lifecycle(
        deselected_tests,
        generated_at=generated_at,
        policy_payload=_load_deselection_policy_payload(vault, args.deselection_policy),
    )
    return collect_pytest_nodeid_digest(
        vault,
        args.command,
        timeout_seconds=args.collect_timeout_seconds,
        collection_manifest_out=args.out if args.collection_only else None,
        suite=args.suite,
        policy_path=args.policy,
        context=runtime_context,
        deselected_tests=deselected_tests,
        deselection_lifecycle=deselection_lifecycle,
    )


def _load_json_object(vault: Path, path_value: str) -> dict[str, Any]:
    path = Path(path_value)
    if not path.is_absolute():
        path = vault / path
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"JSON artifact must be an object: {display_path(vault, path)}")
    return payload


def _run_full_suite_sidecar_validation_cli(
    vault: Path, args: argparse.Namespace
) -> int:
    try:
        summary = _load_summary(vault, args.full_summary)
        collection_path = Path(args.full_collection_manifest)
        if not collection_path.is_absolute():
            collection_path = vault / collection_path
        collection_bytes = collection_path.read_bytes()
        collection = json.loads(collection_bytes.decode("utf-8"))
        if not isinstance(collection, dict):
            raise ValueError("full collection manifest must be a JSON object")
        validate_collection_manifest_schema(vault, collection)
        junit_path = Path(args.junit_xml_path)
        if not junit_path.is_absolute():
            junit_path = vault / junit_path
        counts = validate_full_suite_evidence_bindings(
            summary,
            collection,
            collection_bytes=collection_bytes,
            junit_bytes=junit_path.read_bytes(),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        print(
            f"full-suite sidecar validation failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"status": "pass", **counts}, ensure_ascii=False, indent=2))
    return 0


def _run_collection_only_cli(vault: Path, args: argparse.Namespace) -> int:
    digest = _collect_nodeid_digest_for_args(vault, args)
    print(json.dumps(digest or {"status": "failed"}, ensure_ascii=False, indent=2))
    return 0 if isinstance(digest, dict) and digest.get("status") == "collected" else 1


def _run_derived_subset_cli(vault: Path, args: argparse.Namespace) -> int:
    try:
        full_summary = _load_summary(vault, args.full_summary)
        full_manifest = _load_json_object(vault, args.full_collection_manifest)
        selected_manifest = _load_json_object(vault, args.selection_manifest)
        blockers = [
            *validate_collection_manifest_payload(full_manifest),
            *validate_collection_manifest_payload(selected_manifest),
        ]
        if blockers:
            raise ValueError("; ".join(blockers))
        validate_collection_manifest_schema(vault, full_manifest)
        validate_collection_manifest_schema(vault, selected_manifest)
        junit_path = Path(args.junit_xml_path)
        if not junit_path.is_absolute():
            junit_path = vault / junit_path
        junit_evidence = parse_junit_testcases(
            junit_path.read_bytes(), expected_nodeids=full_manifest["nodeids"],
            junit_prefix=summary_junit_prefix(full_summary),
            legacy_bracket_paths=full_summary["execution_environment"].get("junit_legacy_bracket_paths", False),
        )
        report = derive_subset_summary(
            full_summary, junit_evidence, full_manifest, selected_manifest
        )
        _write_and_print_report(vault, report, args.out)
        if args.parity_direct_summary:
            parity = subset_summary_parity(
                report, _load_summary(vault, args.parity_direct_summary)
            )
            print(json.dumps({"derived_direct_parity": parity}, ensure_ascii=False, indent=2))
            if parity["status"] != "pass":
                return 1
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        print(f"derived subset authority failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


def _reuse_without_writing(
    vault: Path, args: argparse.Namespace, existing: dict[str, Any], digest: dict[str, Any] | None,
) -> bool:
    if not args.reuse_only:
        return False
    previous = existing.get("pytest_collect_nodeid_digest", {})
    if digest and previous.get("manifest_sha256") != digest.get("manifest_sha256"):
        if args.refresh_revision_if_same_tree:
            return False
        raise _UnavailableReuseSource("exact reuse requires the recorded collection manifest")
    if args.refresh_revision_if_same_tree:
        if args.reuse_from and (vault / args.reuse_from).resolve() != (vault / args.out).resolve():
            return False
        inputs = _capture_test_policy_inputs(vault, args.policy, digest or previous)
        if any(existing["input_fingerprints"].get(key) != value for key, value in inputs.items()):
            return False
    # A byte-identical manifest at a new path cannot repair a dangling reference in a no-write hit.
    if digest and digest.get("manifest_path") != previous.get("manifest_path") and not collection_manifest_bytes_match(vault, previous):
        raise _UnavailableReuseSource("stored collection manifest changed")
    return True


def _try_reuse(vault: Path, args: argparse.Namespace, digest: dict[str, Any] | None) -> int | None:
    path = vault / (args.reuse_from or args.out)
    report = None
    try:
        with _stable_reuse_source(vault, path) as existing:
            if args.reuse_only and args.collect_nodeids and not args.collection_manifest:
                digest = existing.get("pytest_collect_nodeid_digest")
            diagnostics = reuse_currentness_diagnostics(
                existing, vault=vault, command=args.command, suite=args.suite, collect_nodeids=args.collect_nodeids,
                collect_nodeid_digest=digest, collect_timeout_seconds=args.collect_timeout_seconds,
                deselection_policy_path=args.deselection_policy,
            )
            if diagnostics["reusable"]:
                write_reuse = not _reuse_without_writing(vault, args, existing, digest)
            else:
                write_reuse = bool(
                    args.refresh_revision_if_same_tree and diagnostics["reason"] == REUSE_MISMATCH_SOURCE_REVISION
                    and diagnostics.get("result_reusable")
                )
            if write_reuse:
                report = build_reused_report(
                    vault, existing=existing, command=args.command, suite=args.suite, policy_path=args.policy,
                    collect_nodeids=args.collect_nodeids, collect_nodeid_digest=digest,
                    collect_timeout_seconds=args.collect_timeout_seconds, deselection_policy_path=args.deselection_policy,
                )
    except _UnavailableReuseSource as exc:
        diagnostics = _unavailable_reuse_diagnostics(vault, str(exc))
    else:
        if report is not None:
            _write_and_print_report(vault, report, args.out)
            return 0 if report["status"] == "pass" else 1
        if diagnostics["reusable"]:
            print(json.dumps({
                "summary_mode": "reused", "write_status": "not_written",
                "reused_from": existing.get("generated_at", ""), "reuse_diagnostics": diagnostics,
            }, ensure_ascii=False, indent=2))
            return 0
    if args.reuse_only:
        diagnostics["path"] = report_path(vault, path)
        print(json.dumps({"summary_mode": "single", "reuse_diagnostics": diagnostics}, ensure_ascii=False, indent=2))
        return 1
    return None


def _evidence_artifacts_for_args(
    vault: Path,
    args: argparse.Namespace,
    result: TimedProcessResult,
    executed_inputs: CollectedInputs | None,
) -> list[dict[str, Any]]:
    evidence_artifacts: list[dict[str, Any]] = []
    counts = parse_pytest_counts(result.stdout, result.stderr)
    if args.execution_log_out:
        evidence_artifacts.append(write_execution_log(vault, args.execution_log_out, result))
    if args.junit_xml_path:
        evidence_artifacts.append(
            junit_artifact_identity(
                vault,
                args.junit_xml_path,
                counts=counts,
                writer_prefix=executed_inputs.junit_writer_prefix if executed_inputs else None,
            )
        )
    if args.failed_nodeids_out:
        evidence_artifacts.append(
            write_failed_nodeids_artifact(
                vault,
                args.failed_nodeids_out,
                failed_nodeids=_failed_nodeids(result.stdout),
                expected_count=int(counts.get("failed", 0) or 0) + int(counts.get("errors", 0) or 0),
            )
        )
    return evidence_artifacts


def _execution_heartbeat_callback(
    vault: Path,
    args: argparse.Namespace,
) -> Callable[[CommandHeartbeat], None] | None:
    if int(args.heartbeat_interval_seconds or 0) <= 0:
        return None
    heartbeat_label = str(args.heartbeat_label or "").strip()
    execution_log_out = str(args.execution_log_out or "").strip()
    display_log_path = (
        display_path(vault, vault / execution_log_out)
        if execution_log_out
        else ""
    )

    def emit_heartbeat(heartbeat: CommandHeartbeat) -> None:
        fields = [
            "test-execution-summary-heartbeat",
            f"suite={args.suite}",
            f"heartbeat={heartbeat.heartbeat_index}",
            f"elapsed_seconds={heartbeat.elapsed_seconds:.1f}",
            f"quiet_seconds={heartbeat.quiet_seconds}",
            f"timeout_seconds={heartbeat.timeout_seconds}",
        ]
        if heartbeat_label:
            fields.insert(2, f"shard={heartbeat_label}")
        if display_log_path:
            fields.append(f"log={display_log_path}")
        print(" ".join(fields), file=sys.stderr, flush=True)

    return emit_heartbeat


def _executed_report_for_args(
    vault: Path,
    args: argparse.Namespace,
    *,
    collect_nodeid_digest: dict[str, Any] | None,
) -> tuple[dict[str, Any], int]:
    tested_tree = release_source_tree_fingerprint(vault)
    policy_inputs = _capture_test_policy_inputs(vault, args.policy, collect_nodeid_digest)
    manifest = collect_nodeid_digest if collect_nodeid_digest and collect_nodeid_digest.get("status") == "collected" else None
    initial_environment, initial_inputs = observe_execution_inputs(
        vault, args.command, timeout_seconds=args.collect_timeout_seconds, collect_inputs=manifest is not None,
    )
    if manifest is not None:
        if manifest.get("toolchain_fingerprint") != _toolchain_fingerprint(initial_environment):
            raise ValueError("collection pytest launcher fingerprint mismatch; regenerate the collection manifest")
        if initial_environment["cache_dependent_selection"] and (
            initial_inputs is None or ordered_nodeid_digest(initial_inputs.nodeids) != manifest.get("ordered_nodeids_sha256")
        ):
            raise ValueError("pytest collection changed the selected node IDs; regenerate the collection manifest")
        if initial_inputs is not None and initial_inputs.outcome_marks_sha256 != manifest.get("outcome_marks_sha256"):
            raise ValueError("pytest outcome marks changed; regenerate the collection manifest")
        expected_targets = manifest.get("test_targets_sha256")
        if expected_targets and (
            initial_inputs is None or canonical_json_sha256(_target_fingerprints(vault, initial_inputs.files)) != expected_targets
        ):
            raise ValueError("collection pytest targets changed; regenerate the collection manifest")
    interrupted = False
    executed_inputs = None
    started_at = time.monotonic()
    try:
        heartbeat_callback = _execution_heartbeat_callback(vault, args)
        heartbeat_options = (
            {"heartbeat_interval_seconds": args.heartbeat_interval_seconds, "heartbeat_callback": heartbeat_callback}
            if heartbeat_callback is not None else {}
        )
        result, executed_inputs = execute_test_command(
            args.command, observe=bool(initial_environment["pytest_options_sha256"]), cwd=vault,
            timeout_seconds=args.timeout_seconds, runner=run_with_timeout, **heartbeat_options,
        )
    except KeyboardInterrupt:
        interrupted = True
        result = TimedProcessResult(
            args=[str(item) for item in args.command],
            returncode=130,
            stdout="",
            stderr="KeyboardInterrupt",
            timed_out=False,
            timeout_seconds=args.timeout_seconds,
            termination_reason="interrupted",
        )

    elapsed_ms = max(0, round((time.monotonic() - started_at) * 1000))
    report = build_report(
        vault,
        TestExecutionReportRequest(
            command=args.command, result=result, duration_ms=elapsed_ms, suite=args.suite,
            executed_inputs=executed_inputs,
            policy_path=args.policy, collect_nodeids=args.collect_nodeids, collect_nodeid_digest=collect_nodeid_digest,
            evidence_artifacts=[] if interrupted else _evidence_artifacts_for_args(vault, args, result, executed_inputs),
            collect_timeout_seconds=args.collect_timeout_seconds, deselection_policy_path=args.deselection_policy,
        ),
    )
    _validate_test_policy_inputs(
        vault, policy_inputs, report["input_fingerprints"], operation="test execution",
    )
    if report["source_tree_fingerprint"] != tested_tree:
        if report["status"] == "pass" and report["represents_full_suite"]:
            raise ValueError("source tree changed during test execution")
        # A plugin may write results inside the release tree. Keep the actual
        # diagnostic outcome, bound to its starting tree and ineligible for reuse.
        report.update(source_tree_fingerprint=tested_tree, toolchain_fingerprint="unavailable")
    # Failed runs without a final observation still own their diagnostic report.
    # Only completed observations can be compared with pre-execution inputs.
    if executed_inputs is None and result.returncode:
        return report, 130 if interrupted else 1
    if manifest is not None:
        if initial_inputs != executed_inputs:
            raise ValueError("executed pytest inputs differ from the collection manifest")
    elif executed_inputs is not None:
        executed_inputs.bind_environment(initial_environment)
    if report["execution_environment"] != initial_environment:
        raise ValueError("pytest execution environment changed during the test command")
    return report, 130 if interrupted else (0 if report["status"] == "pass" else 1)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.reuse_only:
        args.reuse_if_current = True
    vault = Path(args.vault).resolve()
    if args.validate_full_suite_sidecars:
        return _run_full_suite_sidecar_validation_cli(vault, args)
    if args.derive_subset_from_full:
        return _run_derived_subset_cli(vault, args)
    if args.collection_only:
        return _run_collection_only_cli(vault, args)
    if args.aggregate or args.aggregate_from:
        return _run_aggregate_cli(vault, args)

    collect_nodeid_digest = _collect_nodeid_digest_for_args(vault, args)
    if args.reuse_if_current:
        reuse_status = _try_reuse(vault, args, collect_nodeid_digest)
        if reuse_status is not None:
            return reuse_status
    report, returncode = _executed_report_for_args(
        vault,
        args,
        collect_nodeid_digest=collect_nodeid_digest,
    )
    _write_and_print_report(vault, report, args.out)
    return returncode


if __name__ == "__main__":
    raise SystemExit(main())
