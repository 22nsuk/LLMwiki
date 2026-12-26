from __future__ import annotations

import hashlib
import json
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from ops.scripts.core.artifact_binding_runtime import sha256_file
from ops.scripts.core.artifact_envelope_runtime import (
    UNKNOWN_LOCAL_CORPUS_POLICY,
    local_corpus_policy_is_current,
    merge_local_corpus_policy_dependencies,
)
from ops.scripts.core.artifact_freshness_runtime import build_canonical_report_envelope
from ops.scripts.core.artifact_io_runtime import (
    SchemaBackedReportWriteRequest,
    write_schema_backed_report,
)
from ops.scripts.core.policy_runtime import load_policy, report_path
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_runtime import (
    load_schema_with_vault_override,
    validate_or_raise,
)
from ops.scripts.core.source_revision_runtime import resolve_source_revision
from ops.scripts.core.source_tree_fingerprint_runtime import (
    release_source_tree_fingerprint,
)
from ops.scripts.test.test_execution_command_runtime import (
    ordered_nodeid_digest,
    outcome_marks_digest,
    outcome_marks_text,
    recorded_collection_fingerprints,
    recorded_toolchain_fingerprint,
)
from ops.scripts.test.test_execution_evidence_runtime import (
    junit_test_count_from_xml,
    nodeid_outcome_consistency,
    sha256_text,
)
from ops.scripts.test.test_execution_selection_runtime import (
    REPORT_CONTRACT_SUMMARY_SUITE,
    suite_scope_for_key,
)

COLLECTION_MANIFEST_SCHEMA_PATH = "ops/schemas/test-execution-collection-manifest.schema.json"
PRODUCER = "ops.scripts.test_execution_summary"
OUTCOME_LABELS = ("passed", "failed", "errors", "skipped", "xfailed", "xpassed")
JUNIT_SUBTESTS_PASSED_PROPERTY = "llmwiki.subtests_passed"


def canonical_json_sha256(payload: Any) -> str:
    serialized = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return sha256_text(f"{serialized}\n")


def serialized_report_sha256(payload: Any) -> str:
    return sha256_text(f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n")


def _validated_nodeids(nodeids: Sequence[str]) -> list[str]:
    values = [str(nodeid).strip() for nodeid in nodeids]
    invalid = [
        nodeid
        for nodeid in values
        if not nodeid
        or "\n" in nodeid
        or "\r" in nodeid
        or "\\" in nodeid.partition("::")[0]
        or nodeid.startswith("/")
        or ".py::" not in nodeid
    ]
    if invalid:
        raise ValueError(f"invalid canonical pytest nodeid: {invalid[0]!r}")
    duplicates = sorted(
        nodeid for nodeid, count in Counter(values).items() if count > 1
    )
    if duplicates:
        raise ValueError(f"duplicate canonical pytest nodeid: {duplicates[0]}")
    return values


def canonical_nodeids(nodeids: Sequence[str]) -> list[str]:
    return sorted(_validated_nodeids(nodeids))


def nodeids_sha256(nodeids: Sequence[str]) -> str:
    return ordered_nodeid_digest(canonical_nodeids(nodeids))


def build_collection_manifest(
    vault: Path,
    *,
    suite: str,
    semantic_command: str,
    toolchain_fingerprint: str,
    nodeids: Sequence[str],
    selection_kind: str,
    outcome_marks: dict[str, str] | None = None,
    selection_identity: str | None = None,
    test_target_fingerprints: list[dict[str, str]] | None = None,
    deselected_tests: list[dict[str, Any]],
    deselection_lifecycle: dict[str, Any],
    policy_path: str | None = None,
    context: RuntimeContext | None = None,
) -> dict[str, Any]:
    if selection_kind not in {"full_suite", "selector_subset"}:
        raise ValueError(f"unsupported collection selection_kind: {selection_kind}")
    ordered = _validated_nodeids(nodeids)
    policy, resolved_policy_path = load_policy(vault, policy_path)
    runtime_context = context or RuntimeContext.from_policy(policy)
    generated_at = runtime_context.isoformat_z()
    return {
        **build_canonical_report_envelope(
            vault,
            generated_at=generated_at,
            artifact_kind="test_execution_collection_manifest",
            producer=PRODUCER,
            source_command=(
                "python -m ops.scripts.test_execution_summary --collection-only "
                f"--suite {suite} -- <pytest-command>"
            ),
            resolved_policy_path=resolved_policy_path,
            schema_path=COLLECTION_MANIFEST_SCHEMA_PATH,
            source_paths=[
                "ops/scripts/test/test_execution_summary.py",
                "ops/scripts/test/test_execution_derivation_runtime.py",
            ],
            text_inputs={
                "suite": suite,
                "selection_kind": selection_kind,
                **({"pytest_selection": selection_identity} if selection_identity is not None else {}),
                "semantic_command": semantic_command,
                "nodeids": "\n".join(sorted(ordered)),
                **({"pytest_outcome_marks": outcome_marks_text(outcome_marks)} if outcome_marks else {}),
                "pytest_nodeids": "".join(f"{item}\n" for item in ordered),
                "deselected_tests": json.dumps(
                    deselected_tests, sort_keys=True, separators=(",", ":")
                ),
                "deselection_lifecycle": json.dumps(
                    deselection_lifecycle, sort_keys=True, separators=(",", ":")
                ),
            },
        ),
        "suite": suite,
        "selection_kind": selection_kind,
        "semantic_command": semantic_command,
        "semantic_command_sha256": sha256_text(semantic_command),
        "toolchain_fingerprint": toolchain_fingerprint,
        **({"test_target_fingerprints": test_target_fingerprints} if test_target_fingerprints is not None else {}),
        "nodeid_count": len(ordered),
        "nodeids_sha256": nodeids_sha256(ordered),
        "nodeids": ordered,
        **({"outcome_marks": dict(outcome_marks)} if outcome_marks else {}),
        "deselected_tests": deepcopy(deselected_tests),
        "deselection_lifecycle": deepcopy(deselection_lifecycle),
    }


def _collection_manifest_identity(
    manifest: dict[str, Any], *, vault: Path | None = None,
) -> dict[str, str]:
    """Keep a collection's recorded dependencies with every portable reference."""
    return {
        "toolchain_fingerprint": str(manifest["toolchain_fingerprint"]),
        **({"collection_plugins_digest": digest} if (digest := manifest["input_fingerprints"].get("collection_plugins")) else {}),
        **({"test_targets_sha256": canonical_json_sha256(manifest["test_target_fingerprints"])}
           if "test_target_fingerprints" in manifest else {}),
        "manifest_schema": COLLECTION_MANIFEST_SCHEMA_PATH,
        "manifest_nodeids_sha256": str(manifest["nodeids_sha256"]),
        "ordered_nodeids_sha256": ordered_nodeid_digest(manifest["nodeids"]),
        **({"outcome_marks_sha256": marks_digest} if (marks_digest := outcome_marks_digest(manifest.get("outcome_marks", {}))) else {}),
        "source_tree_fingerprint": str(manifest["source_tree_fingerprint"]),
        "source_revision": str(manifest["source_revision"]),
        "local_corpus_policy": merge_local_corpus_policy_dependencies(vault, [manifest]),
    }


def write_collection_manifest(
    vault: Path,
    manifest: dict[str, Any],
    out_path: str | Path,
) -> dict[str, Any]:
    identity = _collection_manifest_identity(manifest, vault=vault)
    destination = write_schema_backed_report(
        SchemaBackedReportWriteRequest(
            vault=vault,
            payload=manifest,
            schema_path=COLLECTION_MANIFEST_SCHEMA_PATH,
            out_path=out_path,
            default_relative_path=str(out_path),
            context="test execution collection manifest schema validation failed",
        )
    )
    return {
        "manifest_path": report_path(vault, destination),
        "manifest_sha256": sha256_file(destination),
        **identity,
    }


def _resolve_collection_manifest_path(
    vault: Path,
    path_value: str | Path,
) -> Path:
    vault_root = vault.resolve()
    path = Path(path_value)
    resolved = (
        path.resolve() if path.is_absolute() else (vault_root / path).resolve()
    )
    if not resolved.is_relative_to(vault_root):
        raise ValueError("collection manifest path is outside vault")
    return resolved


def collection_manifest_bytes_match(vault: Path, digest: dict[str, Any]) -> bool:
    if not digest.get("manifest_path"):
        return True  # Inline collection has no sidecar.
    try:
        path = _resolve_collection_manifest_path(vault, digest["manifest_path"])
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest.get("manifest_sha256")
    except (OSError, ValueError):
        return False


def load_collection_manifest_digest(
    vault: Path,
    path_value: str | Path,
    *,
    expected_suite: str,
    expected_semantic_command: str,
) -> dict[str, Any]:
    path = _resolve_collection_manifest_path(vault, path_value)
    manifest_bytes = path.read_bytes()
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("test execution collection manifest must be a JSON object")
    validate_collection_manifest_schema(vault, manifest)
    blockers = validate_collection_manifest_payload(manifest)
    if blockers:
        raise ValueError("; ".join(blockers))
    if manifest.get("source_tree_fingerprint") != release_source_tree_fingerprint(vault):
        raise ValueError("collection manifest source_tree_fingerprint drift")
    if not local_corpus_policy_is_current(vault, manifest):
        raise ValueError("collection manifest local corpus policy drift")
    if manifest.get("source_revision") != resolve_source_revision(vault).revision:
        raise ValueError("collection manifest source_revision drift")
    if manifest.get("suite") != expected_suite:
        raise ValueError("collection manifest suite mismatch")
    if manifest.get("semantic_command") != expected_semantic_command:
        raise ValueError("collection manifest semantic_command mismatch")
    return {
        "status": "collected",
        "command": str(manifest["semantic_command"]),
        "nodeid_count": int(manifest["nodeid_count"]),
        "sha256": str(manifest["nodeids_sha256"]),
        "reason": "reused exact schema-backed collection manifest",
        "duration_ms": 0,
        "manifest_path": report_path(vault, path),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        **_collection_manifest_identity(manifest, vault=vault),
    }


def _junit_summary_identity(summary: dict[str, Any]) -> dict[str, Any]:
    matches = [
        item
        for item in summary.get("evidence_artifacts", [])
        if isinstance(item, dict) and item.get("kind") == "junit_xml"
    ]
    if len(matches) != 1:
        raise ValueError(
            "full summary must declare exactly one JUnit evidence artifact"
        )
    return matches[0]


def summary_junit_prefix(summary: dict[str, Any]) -> str:
    return str(_junit_summary_identity(summary).get("junit_prefix", summary["execution_environment"].get("junit_prefix", "")))


def _target_pairs(payload: dict[str, Any]) -> set[tuple[str, str]]:
    return {(item["path"], item["sha256"]) for item in payload.get("test_target_fingerprints", [])}


def _validate_full_summary_collection_contract(
    summary: dict[str, Any],
    collection: dict[str, Any],
) -> None:
    blockers = validate_collection_manifest_payload(collection)
    if blockers:
        raise ValueError("collection manifest validation failed: " + "; ".join(blockers))
    if summary.get("status") != "pass" or summary.get("represents_full_suite") is not True:
        raise ValueError("full summary must be passing full-suite evidence")
    if collection.get("selection_kind") != "full_suite":
        raise ValueError("full collection manifest must use selection_kind=full_suite")
    if collection["toolchain_fingerprint"] != recorded_toolchain_fingerprint(summary):
        raise ValueError("summary/collection toolchain_fingerprint mismatch")
    if "test_target_fingerprints" in collection and _target_pairs(collection) != _target_pairs(summary):
        raise ValueError("full collection test files differ from parent execution")
    for field in ("source_revision", "source_tree_fingerprint"):
        if summary.get(field) != collection.get(field):
            raise ValueError(f"summary/collection {field} mismatch")


def validate_summary_collection_digest(
    summary: dict[str, Any],
    collection: dict[str, Any],
    manifest_sha256: str,
) -> None:
    digest = summary.get("pytest_collect_nodeid_digest", {})
    order = ordered_nodeid_digest(collection["nodeids"])
    if order != summary.get("input_fingerprints", {}).get("pytest_nodeids") or order != digest.get("ordered_nodeids_sha256", order):
        raise ValueError("full collection order differs from parent execution; regenerate the full evidence")
    if summary.get("input_fingerprints", {}).get("pytest_outcome_marks") != collection.get("input_fingerprints", {}).get("pytest_outcome_marks"):
        raise ValueError("full collection outcome marks differ from parent execution")
    if digest.get("status") != "collected":
        raise ValueError("full summary collection digest must be collected")
    if digest.get("sha256") != collection.get("nodeids_sha256"):
        raise ValueError("summary/collection nodeid digest mismatch")
    if digest.get("nodeid_count") != collection.get("nodeid_count"):
        raise ValueError("summary/collection nodeid count mismatch")
    if digest.get("manifest_sha256") != manifest_sha256:
        raise ValueError("summary/collection manifest file digest mismatch")
    if digest.get("manifest_nodeids_sha256") != collection.get("nodeids_sha256"):
        raise ValueError("summary/collection manifest nodeid digest mismatch")
    if digest.get("source_revision") != collection.get("source_revision"):
        raise ValueError("summary/collection digest source revision mismatch")
    if digest.get("source_tree_fingerprint") != collection.get(
        "source_tree_fingerprint"
    ):
        raise ValueError("summary/collection digest source tree mismatch")


def _validate_summary_junit_digest(
    summary: dict[str, Any], junit_bytes: bytes
) -> int:
    junit_count = junit_test_count_from_xml(junit_bytes)
    if junit_count is None:
        raise ValueError("JUnit XML is unreadable")
    junit_identity = _junit_summary_identity(summary)
    if junit_identity.get("sha256") != hashlib.sha256(junit_bytes).hexdigest():
        raise ValueError("summary/JUnit digest mismatch")
    if junit_identity.get("observed_count") != junit_count:
        raise ValueError("summary/JUnit test count mismatch")
    if junit_identity.get("consistency_status") != "pass":
        raise ValueError("summary/JUnit consistency is not passing")
    return junit_count


def validate_full_suite_evidence_bindings(
    summary: dict[str, Any],
    collection: dict[str, Any],
    *,
    collection_bytes: bytes,
    junit_bytes: bytes,
) -> dict[str, int]:
    _validate_full_summary_collection_contract(summary, collection)
    validate_summary_collection_digest(summary, collection, hashlib.sha256(collection_bytes).hexdigest())
    junit_count = _validate_summary_junit_digest(summary, junit_bytes)
    environment = summary["execution_environment"]
    _match_junit_cases(junit_bytes, collection["nodeids"], summary_junit_prefix(summary),
                       environment.get("junit_legacy_bracket_paths", False))
    return {
        "collection_count": int(collection["nodeid_count"]),
        "junit_count": junit_count,
    }


def validate_collection_manifest_payload(manifest: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    try:
        nodeids = _validated_nodeids(manifest.get("nodeids", []))
    except (TypeError, ValueError) as exc:
        return [str(exc)]
    if nodeids != manifest.get("nodeids"):
        blockers.append("collection manifest nodeids are not canonical")
    if "skip_marked" in manifest:
        blockers.append("legacy skip-only evidence; regenerate the collection manifest")
    marks = manifest.get("outcome_marks", {})
    if not isinstance(marks, dict) or not all(isinstance(value, str) for value in marks.values()):
        return [*blockers, "collection manifest outcome marks must map node IDs to dispositions"]
    if marks.keys() - set(nodeids) or manifest.get("input_fingerprints", {}).get("pytest_outcome_marks") != outcome_marks_digest(marks):
        blockers.append("collection manifest outcome marks differ from recorded collection")
    recorded_order = manifest.get("input_fingerprints", {}).get("pytest_nodeids")
    if recorded_order is not None and recorded_order != ordered_nodeid_digest(nodeids):
        blockers.append("collection manifest does not preserve its recorded node ID order; regenerate it")
    if int(manifest.get("nodeid_count", -1)) != len(nodeids):
        blockers.append("collection manifest nodeid_count does not match nodeids")
    if manifest.get("nodeids_sha256") != nodeids_sha256(nodeids):
        blockers.append("collection manifest nodeids_sha256 does not match nodeids")
    if not manifest.get("toolchain_fingerprint"):
        blockers.append("collection manifest missing pytest launcher fingerprint; regenerate the manifest")
    command = str(manifest.get("semantic_command", ""))
    if not command:
        blockers.append("collection manifest semantic_command is missing")
    if manifest.get("semantic_command_sha256") != sha256_text(command):
        blockers.append("collection manifest semantic command digest drift")
    return blockers


def validate_collection_manifest_schema(vault: Path, manifest: dict[str, Any]) -> None:
    validate_or_raise(
        manifest,
        load_schema_with_vault_override(vault, COLLECTION_MANIFEST_SCHEMA_PATH),
        context="test execution collection manifest schema validation failed",
    )


def _collection_manifest_reference(
    vault: Path, digest: dict[str, Any]
) -> tuple[Path, dict[str, Any]] | None:
    path_value = str(digest.get("manifest_path", ""))
    if not path_value:
        return None
    try:
        path = _resolve_collection_manifest_path(vault, path_value)
    except ValueError:
        return None
    try:
        manifest_bytes = path.read_bytes()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
        if not isinstance(manifest, dict):
            return None
        validate_collection_manifest_schema(vault, manifest)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    matches = (
        not validate_collection_manifest_payload(manifest)
        and local_corpus_policy_is_current(vault, manifest)
        and hashlib.sha256(manifest_bytes).hexdigest() == digest.get("manifest_sha256")
        and manifest.get("source_tree_fingerprint")
        == digest.get("source_tree_fingerprint")
        and manifest.get("source_revision") == digest.get("source_revision")
        and manifest.get("toolchain_fingerprint") == digest.get("toolchain_fingerprint")
        and manifest.get("nodeid_count") == digest.get("nodeid_count")
        and manifest.get("nodeids_sha256") == digest.get("sha256")
        and ("ordered_nodeids_sha256" not in digest or digest["ordered_nodeids_sha256"] == ordered_nodeid_digest(manifest["nodeids"]))
        and (
            "local_corpus_policy" not in digest
            or digest["local_corpus_policy"]
            == merge_local_corpus_policy_dependencies(vault, [manifest])
        )
    )
    return (path, manifest) if matches else None


def collection_manifest_reference_is_rebindable(
    vault: Path, digest: dict[str, Any]
) -> bool:
    reference = _collection_manifest_reference(vault, digest)
    return bool(
        reference
        and reference[1].get("source_tree_fingerprint")
        == release_source_tree_fingerprint(vault)
    )


def collection_manifest_reference_is_current(
    vault: Path, digest: dict[str, Any]
) -> bool:
    reference = _collection_manifest_reference(vault, digest)
    current_revision = resolve_source_revision(vault).revision
    return bool(
        reference
        and reference[1].get("source_tree_fingerprint")
        == release_source_tree_fingerprint(vault)
        and reference[1].get("source_revision") == current_revision
        and digest.get("source_revision") == current_revision
    )


def rebind_collection_manifest_reference(
    vault: Path, digest: dict[str, Any], out_path: str | Path | None = None,
) -> dict[str, Any]:
    reference = _collection_manifest_reference(vault, digest)
    if (
        reference is None
        or reference[1].get("source_tree_fingerprint")
        != release_source_tree_fingerprint(vault)
    ):
        raise ValueError("collection manifest reference is not same-tree rebindable")
    path, manifest = reference
    revision = resolve_source_revision(vault).revision
    if out_path is None and revision == manifest["source_revision"]:
        return digest
    # Keep the bytes referenced by the execution shard intact across revision refreshes.
    if out_path is None:
        out_path = path.parent / "revisions" / sha256_text(revision) / path.name
    destination = _resolve_collection_manifest_path(vault, out_path)
    if destination == path:
        raise ValueError("aggregate collection output must be separate from the shard manifest")
    rebound = {**manifest, "source_revision": revision}
    identity = write_collection_manifest(vault, rebound, destination)
    return {**digest, **identity}


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _xunit_identity_for_nodeid(nodeid: str, prefix: str, legacy_bracket_paths: bool) -> tuple[str, str]:
    module, separator, tail = nodeid.partition("::")
    if not separator:
        raise ValueError(f"nodeid has no test name: {nodeid}")
    if legacy_bracket_paths and "[" in module:
        # Older pytest JUnit writers split the entire address at the first
        # bracket, even inside the filename. Only the leading path is dotted.
        path, bracket, rest = nodeid.partition("[")
        return prefix, path.replace("/", ".").removesuffix(".py") + bracket + rest
    names, bracket, parameters = tail.partition("[")
    *classes, test = names.split("::")
    classname = ".".join([module.removesuffix(".py").replace("/", "."), *classes])
    return (f"{prefix}.{classname}" if prefix else classname), test + bracket + parameters


def _junit_outcome(testcase: ET.Element) -> str:
    children = [
        child
        for child in testcase
        if _xml_local_name(str(child.tag)) in {"failure", "error", "skipped"}
    ]
    if len(children) > 1:
        raise ValueError("JUnit testcase contains multiple outcome elements")
    if not children:
        return "passed"
    child = children[0]
    tag = _xml_local_name(str(child.tag))
    message = str(child.attrib.get("message", ""))
    if tag == "failure":
        return (
            "xpassed"
            if "xfail-marked test passes unexpectedly" in message
            else "failed"
        )
    if tag == "error":
        return "errors"
    if child.attrib.get("type") == "pytest.xfail":
        return "xfailed"
    return (
        "xpassed" if "xfail-marked test passes unexpectedly" in message else "skipped"
    )


def _junit_integer_attribute(
    element: ET.Element, attribute: str, *, context: str
) -> int:
    value = element.attrib.get(attribute)
    if value is None:
        raise ValueError(f"{context} is missing {attribute!r}")
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{context} has non-integer {attribute!r}: {value!r}") from exc
    if parsed < 0:
        raise ValueError(f"{context} has negative {attribute!r}: {parsed}")
    return parsed


def _leaf_junit_suites(root: ET.Element) -> list[ET.Element]:
    suites = [
        element
        for element in root.iter()
        if _xml_local_name(str(element.tag)) == "testsuite"
    ]
    leaves = [
        suite
        for suite in suites
        if not any(_xml_local_name(str(child.tag)) == "testsuite" for child in suite)
    ]
    if not leaves:
        raise ValueError("JUnit XML contains no leaf testsuite")
    return leaves


def _junit_subtests_passed_property(testcase: ET.Element) -> int | None:
    values = [
        property_element.attrib.get("value")
        for child in testcase
        if _xml_local_name(str(child.tag)) == "properties"
        for property_element in child
        if _xml_local_name(str(property_element.tag)) == "property"
        and property_element.attrib.get("name") == JUNIT_SUBTESTS_PASSED_PROPERTY
    ]
    if len(values) > 1:
        raise ValueError(
            "JUnit testcase contains duplicate "
            f"{JUNIT_SUBTESTS_PASSED_PROPERTY!r} properties"
        )
    if not values:
        return None
    value = values[0]
    if value is None:
        raise ValueError(
            "JUnit testcase property "
            f"{JUNIT_SUBTESTS_PASSED_PROPERTY!r} is missing its value"
        )
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(
            "JUnit testcase property "
            f"{JUNIT_SUBTESTS_PASSED_PROPERTY!r} is not an integer: {value!r}"
        ) from exc
    if parsed < 0:
        raise ValueError(
            "JUnit testcase property "
            f"{JUNIT_SUBTESTS_PASSED_PROPERTY!r} is negative: {parsed}"
        )
    return parsed


def _junit_subtest_total_for_suite(
    suite: ET.Element,
    *,
    testcase_outcomes: list[str],
) -> int:
    context = f"JUnit testsuite {suite.attrib.get('name', '<unnamed>')!r}"
    declared = {
        label: _junit_integer_attribute(suite, label, context=context)
        for label in ("tests", "errors", "failures", "skipped")
    }
    encoded = Counter(testcase_outcomes)
    encoded_raw = {
        "tests": len(testcase_outcomes),
        "errors": int(encoded.get("errors", 0)),
        "failures": int(encoded.get("failed", 0) + encoded.get("xpassed", 0)),
        "skipped": int(encoded.get("skipped", 0) + encoded.get("xfailed", 0)),
    }
    deltas = {label: declared[label] - encoded_raw[label] for label in declared}
    if any(value < 0 for value in deltas.values()):
        raise ValueError(
            f"{context} aggregate counts are smaller than emitted testcases: {deltas}"
        )
    if any(deltas[label] for label in ("errors", "failures", "skipped")):
        raise ValueError(
            f"{context} contains non-passing subtest outcomes that cannot be "
            f"represented by subtests_passed: {deltas}"
        )
    subtests_passed = deltas["tests"]
    declared_passed = (
        declared["tests"]
        - declared["errors"]
        - declared["failures"]
        - declared["skipped"]
    )
    encoded_passed = int(encoded.get("passed", 0))
    if declared_passed - encoded_passed != subtests_passed:
        raise ValueError(f"{context} passing count does not reconcile with testcases")
    return subtests_passed


def _match_junit_cases(
    raw: bytes, expected_nodeids: Sequence[str], junit_prefix: str, legacy_bracket_paths: bool,
) -> list[tuple[ET.Element, list[tuple[str, ET.Element]]]]:
    expected = canonical_nodeids(expected_nodeids)
    identity_map: dict[tuple[str, str], str] = {}
    for nodeid in expected:
        identity = _xunit_identity_for_nodeid(nodeid, junit_prefix, legacy_bracket_paths)
        if identity in identity_map:
            raise ValueError(
                "collection nodeids are ambiguous under pytest xunit2 classname/name: "
                f"{identity_map[identity]} and {nodeid}"
            )
        identity_map[identity] = nodeid
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError(f"JUnit XML is unreadable: {exc}") from exc
    seen: set[str] = set()
    unmatched: list[str] = []
    duplicates: list[str] = []
    suites: list[tuple[ET.Element, list[tuple[str, ET.Element]]]] = []
    for suite in _leaf_junit_suites(root):
        cases: list[tuple[str, ET.Element]] = []
        testcases = [
            child for child in suite if _xml_local_name(str(child.tag)) == "testcase"
        ]
        for testcase in testcases:
            classname = testcase.attrib.get("classname")
            name = testcase.attrib.get("name")
            if classname is None or not name:
                raise ValueError("JUnit testcase is missing xunit2 classname or name")
            matched_nodeid = identity_map.get((classname, name))
            if matched_nodeid is None:
                unmatched.append(f"{classname}::{name}")
                continue
            if matched_nodeid in seen:
                duplicates.append(matched_nodeid)
                continue
            seen.add(matched_nodeid)
            cases.append((matched_nodeid, testcase))
        suites.append((suite, cases))
    missing = sorted(set(expected) - seen)
    if missing or duplicates or unmatched:
        details = []
        if missing:
            details.append(f"missing={missing}")
        if duplicates:
            details.append(f"duplicate={sorted(duplicates)}")
        if unmatched:
            details.append(f"unmatched_or_extra={sorted(unmatched)}")
        raise ValueError(
            "JUnit testcase authority derivation failed: " + "; ".join(details)
        )
    return suites


def verify_execution_nodeids(
    vault: Path, digest: dict[str, Any], junit: dict[str, Any], *, junit_prefix: str, legacy_bracket_paths: bool = False,
) -> None:
    reference = _collection_manifest_reference(vault, digest)
    if reference is None:
        raise ValueError("collection manifest no longer matches its recorded digest")
    payload = (vault / junit["path"]).read_bytes()
    if hashlib.sha256(payload).hexdigest() != junit.get("sha256"):
        raise ValueError("JUnit file no longer matches its recorded digest")
    _match_junit_cases(payload, reference[1]["nodeids"], junit.get("junit_prefix", junit_prefix), legacy_bracket_paths)


def parse_junit_testcases(
    junit_xml: str | bytes,
    *,
    expected_nodeids: Sequence[str],
    junit_prefix: str = "",
    legacy_bracket_paths: bool = False,
) -> dict[str, Any]:
    raw = junit_xml.encode("utf-8") if isinstance(junit_xml, str) else bytes(junit_xml)
    outcomes: dict[str, str] = {}
    suite_cases: list[tuple[ET.Element, list[str]]] = []
    subtests_by_nodeid: dict[str, int | None] = {}
    for suite, cases in _match_junit_cases(raw, expected_nodeids, junit_prefix, legacy_bracket_paths):
        testcase_outcomes = []
        for nodeid, testcase in cases:
            outcome = _junit_outcome(testcase)
            outcomes[nodeid] = outcome
            testcase_outcomes.append(outcome)
            subtests_by_nodeid[nodeid] = _junit_subtests_passed_property(testcase)
        suite_cases.append((suite, testcase_outcomes))
    junit_subtests_passed = sum(
        _junit_subtest_total_for_suite(
            suite,
            testcase_outcomes=testcase_outcomes,
        )
        for suite, testcase_outcomes in suite_cases
    )
    if junit_subtests_passed:
        missing_properties = sorted(
            nodeid for nodeid, value in subtests_by_nodeid.items() if value is None
        )
        if missing_properties:
            raise ValueError(
                "JUnit subtest authority is missing testcase property "
                f"{JUNIT_SUBTESTS_PASSED_PROPERTY!r}: {missing_properties}"
            )
    normalized_subtests_by_nodeid = {
        nodeid: int(value or 0) for nodeid, value in subtests_by_nodeid.items()
    }
    property_total = sum(normalized_subtests_by_nodeid.values())
    if property_total != junit_subtests_passed:
        raise ValueError(
            "JUnit testcase subtest properties do not match testsuite aggregate: "
            f"properties={property_total}, aggregate={junit_subtests_passed}"
        )
    counts = Counter(outcomes.values())
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "testcase_count": len(outcomes),
        "outcomes": dict(sorted(outcomes.items())),
        "counts": {label: int(counts.get(label, 0)) for label in OUTCOME_LABELS},
        "subtests_passed_by_nodeid": dict(
            sorted(normalized_subtests_by_nodeid.items())
        ),
        "subtests_passed": junit_subtests_passed,
    }


def _require_matching_outcomes(
    full_summary: dict[str, Any], junit_evidence: dict[str, Any]
) -> None:
    summary_counts = full_summary.get("counts", {})
    junit_counts = junit_evidence.get("counts", {})
    subtests_by_nodeid = junit_evidence.get("subtests_passed_by_nodeid")
    if not isinstance(subtests_by_nodeid, dict) or any(
        not isinstance(value, int) or isinstance(value, bool) or value < 0
        for value in subtests_by_nodeid.values()
    ):
        raise ValueError("JUnit per-node subtest accounting is malformed")
    junit_subtests_passed = int(junit_evidence.get("subtests_passed", 0) or 0)
    if sum(subtests_by_nodeid.values()) != junit_subtests_passed:
        raise ValueError("JUnit per-node subtest accounting does not match its total")
    mismatched = [
        label
        for label in OUTCOME_LABELS
        if int(summary_counts.get(label, 0) or 0)
        != int(junit_counts.get(label, 0) or 0)
    ]
    if int(summary_counts.get("subtests_passed", 0) or 0) != junit_subtests_passed:
        mismatched.append("subtests_passed")
    if mismatched:
        raise ValueError(
            "JUnit outcomes do not match full-summary counts: "
            + ", ".join(sorted(mismatched))
        )


def _derived_status(counts: dict[str, int]) -> str:
    failed = counts["failed"] + counts["errors"]
    if failed:
        return "partial-pass" if sum(counts.values()) > failed else "fail"
    return "pass"


def _derived_subset_counts(
    junit_evidence: dict[str, Any],
    *,
    full_set: set[str],
    selected: list[str],
    outcomes: dict[str, Any],
) -> dict[str, int]:
    subtests_by_nodeid = junit_evidence.get("subtests_passed_by_nodeid", {})
    if set(subtests_by_nodeid) != full_set:
        raise ValueError(
            "JUnit subtest-accounting nodeids do not exactly match full collection manifest"
        )
    subset_counter = Counter(str(outcomes[nodeid]) for nodeid in selected)
    counts = {label: int(subset_counter.get(label, 0)) for label in OUTCOME_LABELS}
    counts["warnings"] = 0
    counts["subtests_passed"] = sum(
        int(subtests_by_nodeid[nodeid]) for nodeid in selected
    )
    return counts


def _derived_subset_deselection_metadata(
    selected_manifest: dict[str, Any],
    *,
    full_set: set[str],
    selected: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any], int, int]:
    deselected_tests = deepcopy(selected_manifest.get("deselected_tests", []))
    lifecycle = deepcopy(selected_manifest.get("deselection_lifecycle", {}))
    policy_deselected_count = len(deselected_tests)
    excluded_count = len(full_set) - len(selected)
    if policy_deselected_count > excluded_count:
        raise ValueError(
            "selected deselection metadata exceeds full-to-subset deselection count"
        )
    # The selected manifest is post-selector collection evidence. The excluded
    # selector cohort stays explicit in derivation counts, not as observed stdout.
    marker_deselected_count = 0
    return (
        deselected_tests,
        lifecycle,
        policy_deselected_count,
        marker_deselected_count,
    )


def _derived_input_fingerprints(
    full_summary: dict[str, Any],
    junit_evidence: dict[str, Any],
    collection_manifest: dict[str, Any],
    selected_manifest: dict[str, Any],
) -> dict[str, str]:
    fingerprints = {
        "parent_summary": canonical_json_sha256(full_summary),
        "junit_xml": str(junit_evidence["sha256"]),
        "full_collection_manifest": canonical_json_sha256(collection_manifest),
        "selected_collection_manifest": canonical_json_sha256(selected_manifest),
        "selector_semantic_command": str(
            selected_manifest["semantic_command_sha256"]
        ),
    }
    fingerprints.update(recorded_collection_fingerprints(selected_manifest))
    if selection := selected_manifest.get("input_fingerprints", {}).get("pytest_selection"):
        fingerprints["pytest_selection"] = selection
    # Keep policy binding even without an overlay so its creation invalidates
    # derived evidence through the same freshness checks as direct reports.
    for key in ("policy", "custom_policy_path"):
        value = full_summary.get("input_fingerprints", {}).get(key)
        if value is not None:
            fingerprints[key] = str(value)
    dependency = merge_local_corpus_policy_dependencies(
        None, [full_summary, collection_manifest, selected_manifest]
    )
    if dependency == UNKNOWN_LOCAL_CORPUS_POLICY:
        raise ValueError("collection local corpus policy drift")
    fingerprints["local_corpus_policy"] = dependency
    return fingerprints


def _build_validated_subset_summary(
    full_summary: dict[str, Any],
    junit_evidence: dict[str, Any],
    collection_manifest: dict[str, Any],
    selected_manifest: dict[str, Any],
    *,
    full_set: set[str],
    selected: list[str],
    outcomes: dict[str, Any],
) -> dict[str, Any]:
    counts = _derived_subset_counts(
        junit_evidence,
        full_set=full_set,
        selected=selected,
        outcomes=outcomes,
    )
    (
        deselected_tests,
        lifecycle,
        policy_deselected_count,
        marker_deselected_count,
    ) = _derived_subset_deselection_metadata(
        selected_manifest,
        full_set=full_set,
        selected=selected,
    )
    semantic_command = str(selected_manifest["semantic_command"])
    selected_digest = str(selected_manifest["nodeids_sha256"])
    status = _derived_status(counts)
    selected_suite = str(selected_manifest.get("suite", "")).strip()
    if not selected_suite:
        raise ValueError("selected collection manifest suite is missing")
    suite_key = selected_suite.lower().replace("_", "-")
    suite_scope = (
        "report_contract_summary"
        if suite_key == REPORT_CONTRACT_SUMMARY_SUITE
        else suite_scope_for_key(suite_key)
    )
    derived_subset_reason = (
        "derived report-contract subset of exact full-suite evidence"
        if suite_key == REPORT_CONTRACT_SUMMARY_SUITE
        else f"derived {selected_suite} subset of exact full-suite evidence"
    )
    derived = deepcopy(full_summary)
    derived.update(
        {
            "source_command": "python -m ops.scripts.test_execution_summary --derive-subset-from-full",
            "input_fingerprints": _derived_input_fingerprints(
                full_summary,
                junit_evidence,
                collection_manifest,
                selected_manifest,
            ),
            "suite": selected_suite,
            "suite_scope": suite_scope,
            "represents_full_suite": False,
            "not_full_suite_reason": derived_subset_reason,
            "full_suite_evidence": {
                **deepcopy(full_summary["full_suite_evidence"]),
                "status": "not_represented",
                "reason": "this exact subset is bound to parent full-suite evidence",
            },
            "status": status,
            "command": semantic_command,
            "semantic_command": semantic_command,
            "returncode": 0 if status == "pass" else 1,
            "timed_out": False,
            "termination_reason": "derived_from_full_suite_junit",
            "duration_ms": 0,
            "duration_telemetry": {
                "command_duration_ms": 0,
                "collect_only_duration_ms": 0,
                "total_wall_time_ms": 0,
                "total_wall_time_source": "command_plus_collect_only",
            },
            "counts": counts,
            "test_target_fingerprints": deepcopy(selected_manifest.get("test_target_fingerprints", full_summary.get("test_target_fingerprints", []))),
            "deselected_tests": deselected_tests,
            "deselection_lifecycle": lifecycle,
            "pytest_marker_deselected_count": marker_deselected_count,
            "policy_deselected_count": policy_deselected_count,
            "pytest_collect_nodeid_digest": {
                "status": "collected",
                "command": semantic_command,
                "nodeid_count": len(selected),
                "sha256": selected_digest,
                "reason": "exact selected collection manifest",
                **_collection_manifest_identity(selected_manifest),
            },
            "nodeid_outcome_consistency": nodeid_outcome_consistency(
                counts, {"status": "collected", "nodeid_count": len(selected)}
            ),
            "evidence_artifacts": [],
            "evidence_artifact_consistency": {
                "status": "skipped",
                "checked_artifact_count": 0,
                "checks": [],
                "blockers": [],
            },
            "stdout_tail": "",
            "stderr_tail": "",
            "summary_mode": "derived",
            "evidence_origin": "derived_full_suite",
            "derivation": {
                "parent_summary_sha256": canonical_json_sha256(full_summary),
                "junit_sha256": str(junit_evidence["sha256"]),
                "full_collection_manifest_sha256": canonical_json_sha256(
                    collection_manifest
                ),
                "full_collection_nodeids_sha256": str(
                    collection_manifest["nodeids_sha256"]
                ),
                "full_collection_nodeid_count": int(
                    collection_manifest["nodeid_count"]
                ),
                "selected_collection_manifest_sha256": canonical_json_sha256(
                    selected_manifest
                ),
                "selected_collection_nodeids_sha256": selected_digest,
                "selected_collection_nodeid_count": len(selected),
                "selector_semantic_command_sha256": str(
                    selected_manifest["semantic_command_sha256"]
                ),
            },
        }
    )
    for field in ("shards", "reused_from", "release_contract_diagnosis"):
        derived.pop(field, None)
    return derived


def derive_subset_summary(
    full_summary: dict[str, Any],
    junit_evidence: dict[str, Any],
    collection_manifest: dict[str, Any],
    selected_nodeids: Sequence[str] | dict[str, Any],
) -> dict[str, Any]:
    """Derive targeted summary evidence without filesystem or clock access."""
    if isinstance(selected_nodeids, dict):
        selected_manifest = selected_nodeids
    else:
        exact_nodeids = _validated_nodeids(selected_nodeids)
        semantic_command = f"exact-nodeid-selection:{nodeids_sha256(exact_nodeids)}"
        selected_manifest = {
            "suite": REPORT_CONTRACT_SUMMARY_SUITE,
            "nodeids": exact_nodeids,
            "nodeid_count": len(exact_nodeids),
            "nodeids_sha256": nodeids_sha256(exact_nodeids),
            "semantic_command": semantic_command,
            "semantic_command_sha256": sha256_text(semantic_command),
            "selection_kind": "selector_subset",
            "toolchain_fingerprint": full_summary["toolchain_fingerprint"],
            "source_tree_fingerprint": full_summary.get("source_tree_fingerprint"),
            "source_revision": full_summary.get("source_revision"),
            "deselected_tests": [],
            "deselection_lifecycle": deepcopy(full_summary.get("deselection_lifecycle", {})),
        }
    if not isinstance(selected_nodeids, dict):
        policy_inputs = {
            key: value
            for key, value in full_summary.get("input_fingerprints", {}).items()
            if key in {"local_corpus_policy", "custom_policy_path"}
        }
        if policy_inputs:
            selected_manifest["input_fingerprints"] = policy_inputs
    _validate_full_summary_collection_contract(full_summary, collection_manifest)
    blockers = validate_collection_manifest_payload(selected_manifest)
    if blockers:
        raise ValueError("collection manifest validation failed: " + "; ".join(blockers))
    if selected_manifest.get("selection_kind") != "selector_subset":
        raise ValueError(
            "selected collection manifest must use selection_kind=selector_subset"
        )
    if selected_manifest["toolchain_fingerprint"] != recorded_toolchain_fingerprint(full_summary):
        raise ValueError("selected collection toolchain_fingerprint mismatch")
    for field in ("source_tree_fingerprint", "source_revision"):
        if selected_manifest.get(field) != full_summary.get(field):
            raise ValueError(f"selected collection {field} drift")
    parent_targets = _target_pairs(full_summary)
    if not _target_pairs(selected_manifest).issubset(parent_targets):
        raise ValueError("selected collection test file differs from parent execution")
    validate_summary_collection_digest(full_summary, collection_manifest, serialized_report_sha256(collection_manifest))
    expected_junit_sha = next(
        (
            str(item.get("sha256", ""))
            for item in full_summary.get("evidence_artifacts", [])
            if isinstance(item, dict) and item.get("kind") == "junit_xml"
        ),
        "",
    )
    if not expected_junit_sha or expected_junit_sha != junit_evidence.get("sha256"):
        raise ValueError("JUnit digest drift from parent summary")
    _require_matching_outcomes(full_summary, junit_evidence)
    full_set = set(collection_manifest["nodeids"])
    selected = selected_manifest["nodeids"]
    selected_set = set(selected)
    parent_marks = {nodeid: value for nodeid, value in collection_manifest.get("outcome_marks", {}).items() if nodeid in selected_set}
    if isinstance(selected_nodeids, dict):
        if selected_manifest.get("outcome_marks", {}) != parent_marks:
            raise ValueError("selected collection outcome marks differ from parent execution")
    elif parent_marks:
        selected_manifest["outcome_marks"] = parent_marks
        selected_manifest.setdefault("input_fingerprints", {})["pytest_outcome_marks"] = outcome_marks_digest(parent_marks)
    extra_selected = sorted(selected_set - full_set)
    if extra_selected:
        raise ValueError(
            f"selected collection is not a subset of full collection: {extra_selected}"
        )
    if isinstance(selected_nodeids, dict) and not selected_manifest.get("input_fingerprints", {}).get("pytest_nodeids"):
        raise ValueError("selected collection order is missing; regenerate the selection manifest")
    if selected != [nodeid for nodeid in collection_manifest["nodeids"] if nodeid in selected_set]:
        raise ValueError("selected collection changes the relative order of parent tests")
    outcomes = junit_evidence.get("outcomes", {})
    if set(outcomes) != full_set:
        raise ValueError(
            "JUnit outcome nodeids do not exactly match full collection manifest"
        )
    return _build_validated_subset_summary(
        full_summary,
        junit_evidence,
        collection_manifest,
        selected_manifest,
        full_set=full_set,
        selected=selected,
        outcomes=outcomes,
    )


def _lifecycle_without_clock(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key != "checked_at"}


def subset_summary_parity(
    derived_summary: dict[str, Any], direct_summary: dict[str, Any]
) -> dict[str, Any]:
    checks = {
        "status": derived_summary.get("status") == direct_summary.get("status"),
        "semantic_command": derived_summary.get("semantic_command")
        == direct_summary.get("semantic_command"),
        "counts": derived_summary.get("counts") == direct_summary.get("counts"),
        "nodeid_digest": derived_summary.get("pytest_collect_nodeid_digest", {}).get(
            "sha256"
        )
        == direct_summary.get("pytest_collect_nodeid_digest", {}).get("sha256"),
        "nodeid_count": derived_summary.get("pytest_collect_nodeid_digest", {}).get(
            "nodeid_count"
        )
        == direct_summary.get("pytest_collect_nodeid_digest", {}).get("nodeid_count"),
        "deselected_tests": derived_summary.get("deselected_tests")
        == direct_summary.get("deselected_tests"),
        "deselection_lifecycle": _lifecycle_without_clock(
            derived_summary.get("deselection_lifecycle")
        )
        == _lifecycle_without_clock(direct_summary.get("deselection_lifecycle")),
        "pytest_marker_deselected_count": derived_summary.get(
            "pytest_marker_deselected_count"
        )
        == direct_summary.get("pytest_marker_deselected_count"),
        "policy_deselected_count": derived_summary.get("policy_deselected_count")
        == direct_summary.get("policy_deselected_count"),
    }
    failed = [name for name, matches in checks.items() if not matches]
    return {
        "status": "pass" if not failed else "fail",
        "checks": checks,
        "blockers": [f"derived/direct parity mismatch: {name}" for name in failed],
    }
