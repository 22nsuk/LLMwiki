from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ops.scripts.core.source_revision_runtime import resolve_source_revision
from ops.scripts.core.source_tree_fingerprint_runtime import (
    release_source_tree_fingerprint,
)
from ops.scripts.test.test_execution_command_runtime import (
    recorded_collection_fingerprints,
    recorded_toolchain_fingerprint,
)
from ops.scripts.test.test_execution_evidence_runtime import execution_evidence_failures

REUSE_MISMATCH_SOURCE_TREE = "source_tree_mismatch"
REUSE_MISMATCH_SOURCE_REVISION = "source_revision_mismatch"
REUSE_MISMATCH_COMMAND_IDENTITY = "command_identity_mismatch"
REUSE_MISMATCH_INTERPRETER_TOOLCHAIN = "interpreter_toolchain_mismatch"
REUSE_MISMATCH_MISSING_SUMMARY = "missing_summary"
REUSE_MISMATCH_CODES = {
    REUSE_MISMATCH_SOURCE_TREE,
    REUSE_MISMATCH_SOURCE_REVISION,
    REUSE_MISMATCH_COMMAND_IDENTITY,
    REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
    REUSE_MISMATCH_MISSING_SUMMARY,
}


@dataclass(frozen=True)
class ReuseCurrentnessRequest:
    existing: dict[str, Any]
    suite: str
    current_source_revision: str
    current_source_tree_fingerprint: str
    current_semantic_command: str
    current_toolchain_fingerprint: str
    current_display_command: str
    current_target_fingerprints: list[dict[str, Any]]
    current_deselected_tests: list[dict[str, Any]]
    current_deselection_lifecycle: dict[str, Any]
    collect_nodeids: bool
    collect_nodeid_digest: dict[str, Any] | None
    local_corpus_policy_current: bool = True
    evidence_artifacts_current: bool = True
    current_collection_fingerprints: dict[str, str] | None = None
    cache_dependent_selection: bool = False


def _test_target_fingerprints_match(left: object, right: object) -> bool:
    if not isinstance(left, list) or not isinstance(right, list):
        return False
    left_items = sorted(
        (str(item.get("path", "")), str(item.get("sha256", "")))
        for item in left
        if isinstance(item, dict)
    )
    right_items = sorted(
        (str(item.get("path", "")), str(item.get("sha256", "")))
        for item in right
        if isinstance(item, dict)
    )
    return left_items == right_items


def _deselected_tests_match(left: object, right: object) -> bool:
    if not isinstance(left, list) or not isinstance(right, list):
        return False
    return json.dumps(left, sort_keys=True, separators=(",", ":")) == json.dumps(
        right,
        sort_keys=True,
        separators=(",", ":"),
    )


def _collect_nodeid_digest_matches(
    existing: dict[str, Any],
    current: dict[str, Any] | None,
    *,
    collect_nodeids: bool,
) -> bool:
    if not collect_nodeids:
        return True
    if current is None or current.get("status") != "collected":
        return False
    existing_digest = existing.get("pytest_collect_nodeid_digest")
    if not isinstance(existing_digest, dict):
        return False
    return (
        existing_digest.get("status") == "collected"
        and ("toolchain_fingerprint" not in current
             or current["toolchain_fingerprint"] == existing.get("toolchain_fingerprint"))
        and ("ordered_nodeids_sha256" not in current
             or current["ordered_nodeids_sha256"] == existing.get("input_fingerprints", {}).get("pytest_nodeids"))
        and current.get("outcome_marks_sha256") == existing.get("input_fingerprints", {}).get("pytest_outcome_marks")
        and existing_digest.get("test_targets_sha256") == current.get("test_targets_sha256")
        and existing_digest.get("nodeid_count") == current.get("nodeid_count")
        and existing_digest.get("sha256") == current.get("sha256")
    )


def _existing_toolchain_fingerprint(existing: dict[str, Any]) -> str:
    if "execution_environment" in existing:
        return recorded_toolchain_fingerprint(existing)
    return str(existing.get("toolchain_fingerprint", "")).strip()


def _existing_semantic_command(existing: dict[str, Any]) -> str:
    semantic = str(existing.get("semantic_command") or "").strip()
    if semantic:
        return semantic
    return str(existing.get("command") or "").strip()


def _reuse_failure(
    *,
    reason: str,
    current_source_revision: str,
    observed_source_revision: str,
    current_source_tree_fingerprint: str,
    observed_source_tree_fingerprint: str,
    checks: dict[str, bool],
) -> dict[str, Any]:
    if reason not in REUSE_MISMATCH_CODES:
        raise ValueError(f"unsupported reuse mismatch reason: {reason}")
    return {
        "reusable": False,
        "result_reusable": bool(checks.get("result_reusable", False)),
        "reason": reason,
        "current_source_revision": current_source_revision,
        "observed_source_revision": observed_source_revision,
        "current_source_tree_fingerprint": current_source_tree_fingerprint,
        "observed_source_tree_fingerprint": observed_source_tree_fingerprint,
        "executable_path_differs_only": False,
        "checks": checks,
    }


def _coerce_reuse_currentness_request(
    request: ReuseCurrentnessRequest | dict[str, Any] | None,
    legacy_kwargs: dict[str, Any],
) -> ReuseCurrentnessRequest:
    if isinstance(request, ReuseCurrentnessRequest):
        if legacy_kwargs:
            names = ", ".join(sorted(legacy_kwargs))
            raise TypeError(f"request cannot be combined with legacy keyword arguments: {names}")
        return request
    existing = request if isinstance(request, dict) else legacy_kwargs.pop("existing")
    return ReuseCurrentnessRequest(existing=existing, **legacy_kwargs)


def _summary_header_checks(existing: dict[str, Any]) -> dict[str, bool]:
    return {
        "artifact_kind": existing.get("artifact_kind") == "test_execution_summary",
        "status": existing.get("status") == "pass",
    }


def _recorded_command_checks(
    existing: dict[str, Any], *, suite: str, current_semantic_command: str, collect_nodeids: bool,
) -> dict[str, bool]:
    existing_lifecycle = existing.get("deselection_lifecycle")
    if not isinstance(existing_lifecycle, dict):
        existing_lifecycle = {}
    return {
        "suite": existing.get("suite") == suite,
        "execution_evidence": not execution_evidence_failures(
            existing.get("pytest_collect_nodeid_digest", {}),
            existing.get("nodeid_outcome_consistency", {}),
            existing.get("evidence_artifact_consistency", {}),
        ),
        "semantic_command": _existing_semantic_command(existing) == current_semantic_command,
        "existing_deselection_lifecycle": existing_lifecycle.get("status") == "pass",
        "nodeid_outcome_consistency": (
            not collect_nodeids or existing.get("nodeid_outcome_consistency", {}).get("status") == "pass"
        ),
    }


def reuse_preflight_diagnostics(
    vault: Path, existing: dict[str, Any], *, suite: str, current_semantic_command: str, collect_nodeids: bool,
) -> dict[str, Any] | None:
    """Reject conclusive recorded-evidence failures without observing pytest.

    None means that live verification is still required, never that reuse passed.
    """
    checks = _summary_header_checks(existing)
    if not all(checks.values()):
        reason = REUSE_MISMATCH_MISSING_SUMMARY
    else:
        command_checks = _recorded_command_checks(
            existing, suite=suite, current_semantic_command=current_semantic_command, collect_nodeids=collect_nodeids,
        )
        if collect_nodeids and existing.get("pytest_collect_nodeid_digest", {}).get("status") != "collected":
            command_checks["pytest_collect_nodeid_digest"] = False
        if not all(command_checks.values()):
            reason = REUSE_MISMATCH_COMMAND_IDENTITY
        elif _existing_toolchain_fingerprint(existing) in {"", "unavailable"}:
            reason = REUSE_MISMATCH_INTERPRETER_TOOLCHAIN
            checks["toolchain_fingerprint"] = False
        else:
            return None
        # Do not claim the artifact check passed without reopening its sidecars.
        if command_checks["execution_evidence"]:
            del command_checks["execution_evidence"]
        checks.update(command_checks)

    # Preserve source-tree mismatch priority on a rejection, without adding a
    # second source-tree scan to any candidate that needs live verification.
    observed_revision = str(existing.get("source_revision", "")).strip()
    observed_tree = str(existing.get("source_tree_fingerprint", "")).strip()
    current_revision = resolve_source_revision(vault).revision
    current_tree = release_source_tree_fingerprint(vault)
    if reason != REUSE_MISMATCH_MISSING_SUMMARY:
        checks["source_tree_fingerprint"] = observed_tree == current_tree
        checks["source_revision"] = observed_revision == current_revision
        if not checks["source_tree_fingerprint"]:
            reason = REUSE_MISMATCH_SOURCE_TREE
    return _reuse_failure(
        reason=reason, current_source_revision=current_revision,
        observed_source_revision=observed_revision, current_source_tree_fingerprint=current_tree,
        observed_source_tree_fingerprint=observed_tree, checks=checks,
    )


def _command_identity_checks(
    existing: dict[str, Any],
    request: ReuseCurrentnessRequest,
) -> dict[str, bool]:
    checks = _recorded_command_checks(
        existing, suite=request.suite, current_semantic_command=request.current_semantic_command,
        collect_nodeids=request.collect_nodeids,
    )
    checks["execution_evidence"] = checks["execution_evidence"] and request.evidence_artifacts_current
    checks.update({
        "current_deselection_lifecycle": request.current_deselection_lifecycle.get("status")
        == "pass",
        "test_target_fingerprints": _test_target_fingerprints_match(
            existing.get("test_target_fingerprints"),
            request.current_target_fingerprints,
        ),
        "deselected_tests": _deselected_tests_match(
            existing.get("deselected_tests"),
            request.current_deselected_tests,
        ),
        "pytest_collect_nodeid_digest": _collect_nodeid_digest_matches(
            existing,
            request.collect_nodeid_digest,
            collect_nodeids=request.collect_nodeids,
        ),
    })
    if request.current_collection_fingerprints:
        checks["collected_nodeids"] = request.current_collection_fingerprints == recorded_collection_fingerprints(existing)
    if request.cache_dependent_selection:
        checks["selection_independent_of_pytest_cache"] = False
    if not request.local_corpus_policy_current:
        checks["local_corpus_policy"] = False
    return checks


def _reuse_currentness_diagnostics_from_request(
    request: ReuseCurrentnessRequest,
) -> dict[str, Any]:
    existing = request.existing
    observed_source_revision = str(existing.get("source_revision", "")).strip()
    observed_source_tree_fingerprint = str(existing.get("source_tree_fingerprint", "")).strip()
    checks = _summary_header_checks(existing)
    if not existing or not all(checks.values()):
        return _reuse_failure(
            reason=REUSE_MISMATCH_MISSING_SUMMARY,
            current_source_revision=request.current_source_revision,
            observed_source_revision=observed_source_revision,
            current_source_tree_fingerprint=request.current_source_tree_fingerprint,
            observed_source_tree_fingerprint=observed_source_tree_fingerprint,
            checks=checks,
        )

    checks["source_tree_fingerprint"] = (
        observed_source_tree_fingerprint == request.current_source_tree_fingerprint
    )
    if not checks["source_tree_fingerprint"]:
        return _reuse_failure(
            reason=REUSE_MISMATCH_SOURCE_TREE,
            current_source_revision=request.current_source_revision,
            observed_source_revision=observed_source_revision,
            current_source_tree_fingerprint=request.current_source_tree_fingerprint,
            observed_source_tree_fingerprint=observed_source_tree_fingerprint,
            checks=checks,
        )

    checks["source_revision"] = observed_source_revision == request.current_source_revision

    existing_semantic_command = _existing_semantic_command(existing)
    command_checks = _command_identity_checks(existing, request)
    checks.update(command_checks)
    if not all(command_checks.values()):
        return _reuse_failure(
            reason=REUSE_MISMATCH_COMMAND_IDENTITY,
            current_source_revision=request.current_source_revision,
            observed_source_revision=observed_source_revision,
            current_source_tree_fingerprint=request.current_source_tree_fingerprint,
            observed_source_tree_fingerprint=observed_source_tree_fingerprint,
            checks=checks,
        )

    existing_toolchain_fingerprint = _existing_toolchain_fingerprint(existing)
    checks["toolchain_fingerprint"] = (
        existing_toolchain_fingerprint not in {"", "unavailable"}
        and existing_toolchain_fingerprint == request.current_toolchain_fingerprint
    )
    if not checks["toolchain_fingerprint"]:
        return _reuse_failure(
            reason=REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
            current_source_revision=request.current_source_revision,
            observed_source_revision=observed_source_revision,
            current_source_tree_fingerprint=request.current_source_tree_fingerprint,
            observed_source_tree_fingerprint=observed_source_tree_fingerprint,
            checks=checks,
        )

    checks["result_reusable"] = True
    if not checks["source_revision"]:
        return _reuse_failure(
            reason=REUSE_MISMATCH_SOURCE_REVISION,
            current_source_revision=request.current_source_revision,
            observed_source_revision=observed_source_revision,
            current_source_tree_fingerprint=request.current_source_tree_fingerprint,
            observed_source_tree_fingerprint=observed_source_tree_fingerprint,
            checks=checks,
        )

    existing_display_command = str(existing.get("command") or "").strip()
    executable_path_differs_only = (
        bool(existing_display_command)
        and existing_display_command != request.current_display_command
        and existing_semantic_command == request.current_semantic_command
    )
    return {
        "reusable": True,
        "result_reusable": True,
        "reason": None,
        "current_source_revision": request.current_source_revision,
        "observed_source_revision": observed_source_revision,
        "current_source_tree_fingerprint": request.current_source_tree_fingerprint,
        "observed_source_tree_fingerprint": observed_source_tree_fingerprint,
        "executable_path_differs_only": executable_path_differs_only,
        "checks": checks,
    }


def reuse_currentness_diagnostics_from_state(
    request: ReuseCurrentnessRequest | dict[str, Any] | None = None,
    **legacy_kwargs: Any,
) -> dict[str, Any]:
    return _reuse_currentness_diagnostics_from_request(
        _coerce_reuse_currentness_request(request, legacy_kwargs)
    )
