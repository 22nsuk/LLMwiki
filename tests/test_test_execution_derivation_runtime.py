from __future__ import annotations

import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from ops.scripts.core.artifact_freshness_runtime import (
    build_report as build_freshness_report,
)
from ops.scripts.core.command_runtime import TimedProcessResult
from ops.scripts.core.policy_runtime import (
    DEFAULT_POLICY_PATH,
    LOCAL_CORPUS_POLICY_PATH,
    load_policy,
    write_local_corpus_policy,
)
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_runtime import load_schema, validate_with_schema
from ops.scripts.test.test_execution_command_runtime import (
    observe_execution_inputs,
    ordered_nodeid_digest,
    probe_collected_inputs,
    toolchain_fingerprint,
)
from ops.scripts.test.test_execution_derivation_runtime import (
    JUNIT_SUBTESTS_PASSED_PROPERTY,
    build_collection_manifest,
    collection_manifest_reference_is_current,
    collection_manifest_reference_is_rebindable,
    derive_subset_summary,
    load_collection_manifest_digest,
    nodeids_sha256,
    parse_junit_testcases,
    serialized_report_sha256,
    subset_summary_parity,
    validate_full_suite_evidence_bindings,
    write_collection_manifest,
)
from ops.scripts.test.test_execution_summary import (
    build_aggregate_report,
    build_report,
    main as summary_main,
    write_report,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]
REPO_ROOT = Path(__file__).resolve().parents[1]
FIXED_CONTEXT = RuntimeContext(
    display_timezone=dt.UTC,
    clock=lambda: dt.datetime(2026, 7, 12, 0, 0, tzinfo=dt.UTC),
)


def _lifecycle() -> dict[str, object]:
    return {
        "status": "pass",
        "checked_at": "2026-07-12T00:00:00Z",
        "actual_deselected_count": 0,
        "max_allowed_deselected_count": 0,
        "over_budget": False,
        "expired_count": 0,
        "release_blocking_count": 0,
        "missing_lifecycle_count": 0,
        "duplicate_policy_entry_count": 0,
        "unused_policy_entry_count": 0,
        "risk_owner": "",
        "expires_at": "",
        "count_increase_gate_effect": "none",
        "expiry_gate_effect": "none",
        "next_action": "none",
        "blockers": [],
    }


def _junit_xml() -> bytes:
    return b"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="2">
  <testcase classname="tests.test_sample" name="test_function[value-a]" time="0.001" />
  <testcase classname="tests.test_sample.TestGroup" name="test_method[value-b]" time="0.001" />
</testsuite></testsuites>
"""


def _junit_xml_with_subtests(
    *,
    first_property: str = "2",
    second_property: str = "1",
    tests: str = "5",
) -> bytes:
    return f"""<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="pytest" errors="0" failures="0" skipped="0" tests="{tests}">
  <testcase classname="tests.test_sample" name="test_function[value-a]" time="0.001">
    <properties><property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="{first_property}" /></properties>
  </testcase>
  <testcase classname="tests.test_sample.TestGroup" name="test_method[value-b]" time="0.001">
    <properties><property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="{second_property}" /></properties>
  </testcase>
</testsuite></testsuites>
""".encode()


def test_xunit2_classname_name_and_parametrized_names_map_to_canonical_nodeids() -> (
    None
):
    nodeids = [
        "tests/test_sample.py::test_function[value-a]",
        "tests/test_sample.py::TestGroup::test_method[value-b]",
    ]

    evidence = parse_junit_testcases(_junit_xml(), expected_nodeids=nodeids)

    assert evidence["testcase_count"] == 2
    assert evidence["counts"]["passed"] == 2
    assert list(evidence["outcomes"]) == sorted(nodeids)
    assert evidence["subtests_passed"] == 0
    assert evidence["subtests_passed_by_nodeid"] == dict.fromkeys(sorted(nodeids), 0)


def test_pytest8_bracket_path_requires_exact_junit_identity() -> None:
    nodeid = "tests/[slug]/test_route.py::test_index"
    xml = (
        '<testsuite name="pytest" tests="1" errors="0" failures="0" skipped="0">'
        '<testcase classname="" name="tests.[slug]/test_route.py::test_index"/>'
        '</testsuite>'
    )
    assert parse_junit_testcases(xml, expected_nodeids=[nodeid], legacy_bracket_paths=True)["outcomes"] == {
        nodeid: "passed",
    }
    with pytest.raises(ValueError, match="unmatched_or_extra"):
        parse_junit_testcases(xml, expected_nodeids=[nodeid])
    with pytest.raises(ValueError, match="missing xunit2 classname"):
        parse_junit_testcases(xml.replace(' classname=""', ''), expected_nodeids=[nodeid], legacy_bracket_paths=True)


@pytest.mark.parametrize(
    "parameter_id",
    [
        pytest.param("a::b", id="double-colon"),
        pytest.param("]::part", id="closing-bracket-before-double-colon"),
        pytest.param(r"        if b:\n", id="escaped-newline"),
        pytest.param(r"folder\file", id="windows-path-value"),
    ],
)
def test_xunit2_parametrized_name_preserves_parameter_id(parameter_id: str) -> None:
    nodeid = f"tests/test_param.py::test_value[{parameter_id}]"
    xml = (
        '<testsuite name="pytest" tests="1" errors="0" failures="0" skipped="0">'
        f'<testcase classname="tests.test_param" name="test_value[{parameter_id}]" />'
        "</testsuite>"
    )

    evidence = parse_junit_testcases(xml, expected_nodeids=[nodeid])

    assert evidence["outcomes"] == {nodeid: "passed"}


@pytest.mark.parametrize(
    "nodeid",
    [
        pytest.param(r"tests\test_param.py::test_value", id="windows-file-path"),
        pytest.param("/tests/test_param.py::test_value", id="absolute-file-path"),
        pytest.param("tests/test_param.py::test_value[a\nb]", id="literal-newline"),
        pytest.param("tests/test_param.py::test_value[a\rb]", id="literal-carriage-return"),
    ],
)
def test_collection_digest_rejects_noncanonical_paths_and_line_breaks(nodeid: str) -> None:
    with pytest.raises(ValueError, match="invalid canonical pytest nodeid"):
        nodeids_sha256([nodeid])


def test_xunit2_testcase_properties_account_for_passing_subtests_by_nodeid() -> None:
    nodeids = [
        "tests/test_sample.py::test_function[value-a]",
        "tests/test_sample.py::TestGroup::test_method[value-b]",
    ]

    evidence = parse_junit_testcases(
        _junit_xml_with_subtests(), expected_nodeids=nodeids
    )

    assert evidence["testcase_count"] == 2
    assert evidence["subtests_passed"] == 3
    assert evidence["subtests_passed_by_nodeid"] == {
        nodeids[0]: 2,
        nodeids[1]: 1,
    }


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        pytest.param(
            _junit_xml_with_subtests().replace(
                f'<property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="1" />'.encode(),
                b"",
            ),
            "missing testcase property",
            id="missing-property",
        ),
        pytest.param(
            _junit_xml_with_subtests().replace(
                f'<property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="2" />'.encode(),
                (
                    f'<property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="2" />'
                    f'<property name="{JUNIT_SUBTESTS_PASSED_PROPERTY}" value="0" />'
                ).encode(),
            ),
            "duplicate",
            id="duplicate-property",
        ),
        pytest.param(
            _junit_xml_with_subtests(first_property="many"),
            "not an integer",
            id="non-integer-property",
        ),
        pytest.param(
            _junit_xml_with_subtests(tests="6"),
            "do not match testsuite aggregate",
            id="aggregate-mismatch",
        ),
    ],
)
def test_subtest_property_authority_fails_closed(xml: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_junit_testcases(
            xml,
            expected_nodeids=[
                "tests/test_sample.py::test_function[value-a]",
                "tests/test_sample.py::TestGroup::test_method[value-b]",
            ],
        )


@pytest.mark.parametrize(
    ("xml", "message"),
    [
        pytest.param(
            b'<testsuite><testcase classname="tests.test_sample" name="test_function[value-a]" /></testsuite>',
            "missing=",
            id="missing-testcase",
        ),
        pytest.param(
            b'<testsuite><testcase classname="tests.test_sample" name="test_function[value-a]" />'
            b'<testcase classname="tests.test_sample" name="test_function[value-a]" /></testsuite>',
            "duplicate=",
            id="duplicate-testcase",
        ),
        pytest.param(
            b'<testsuite><testcase classname="tests.test_sample" name="test_function[value-a]" />'
            b'<testcase classname="tests.test_other" name="test_extra" /></testsuite>',
            "unmatched_or_extra=",
            id="unmatched-testcase",
        ),
        pytest.param(
            b'<testsuite><testcase name="test_function[value-a]" /></testsuite>',
            "missing xunit2",
            id="missing-xunit-identity",
        ),
    ],
)
def test_junit_authority_fails_closed_for_missing_duplicate_unmatched_or_malformed_cases(
    xml: bytes, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_junit_testcases(
            xml,
            expected_nodeids=[
                "tests/test_sample.py::test_function[value-a]",
                "tests/test_sample.py::TestGroup::test_method[value-b]",
            ],
        )


@pytest.mark.parametrize("difference", ["plugin", "rootpath", "shared-parameter"])
def test_derived_cli_rejects_incompatible_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, difference: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    expected_error = "selected collection toolchain_fingerprint mismatch"
    if difference == "rootpath":
        nested = tmp_path / "nested"
        nested.mkdir()
        for root in (tmp_path, nested):
            (root / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
            (root / "tests").mkdir(exist_ok=True)
            (root / "tests/test_case.py").write_text(f"def test_value(): assert {root == tmp_path}\n")
        subset_args = ["nested/tests/test_case.py"]
    elif difference == "shared-parameter":
        (tmp_path / "test_shared.py").write_text(
            "import pytest\nshared = []\n"
            "@pytest.mark.parametrize('values', [shared])\ndef test_prepare(values): values.append('ready')\n"
            "@pytest.mark.parametrize('values', [shared])\ndef test_consume(values): assert values == ['ready']\n"
        )
        subset_args = ["-k", "test_consume"]
        expected_error = "selected collection outcome marks differ from parent execution"
    else:
        (tmp_path / "test_mode.py").write_text(
            "def test_plugin(request): assert request.config.pluginmanager.hasplugin('xdist')\n"
            "def test_other(): pass\n"
        )
        subset_args = ["-k", "test_plugin", "-p", "no:xdist"]
    common = ["--vault", str(tmp_path), "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest"]
    full = "tmp/full.json"
    manifest = "tmp/full.collection.json"
    selected = "tmp/selected.json"
    junit = "tmp/full.xml"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    assert summary_main([*common, "--collection-manifest", manifest, "--out", full, "--junit-xml-path", junit,
                         *command, "--junitxml", junit]) == 0
    subset = [*command, *subset_args]
    assert summary_main([*common, "--out", "tmp/direct.json", *subset]) == 1
    assert summary_main([*common, "--collection-only", "--out", selected, *subset]) == 0
    assert summary_main(["--vault", str(tmp_path), "--derive-subset-from-full", "--out", "tmp/derived.json",
                      "--full-summary", full, "--full-collection-manifest", manifest,
                      "--selection-manifest", selected, "--junit-xml-path", junit]) == 1
    assert expected_error in capsys.readouterr().err
    assert not (tmp_path / "tmp/derived.json").exists()


def test_derivation_requires_parent_relative_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("OPTIONAL_TEST", raising=False)
    (tmp_path / "test_order.py").write_text(
        "import os, pytest\nseen = []\ndef test_z(): seen.append(1)\ndef test_a(): assert seen\n"
        "@pytest.mark.skipif(not os.getenv('OPTIONAL_TEST'), reason='disabled')\ndef test_m(): assert False\n"
    )
    common = ["--vault", str(tmp_path), "--collect-nodeids"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    full, parent, junit, selected = "tmp/full.json", "tmp/parent.json", "tmp/full.xml", "tmp/subset.json"
    assert summary_main([*common, "--suite", "full", "--collection-only", "--out", full, *cmd]) == 0
    assert summary_main([*common, "--suite", "full", "--out", parent, "--collection-manifest", full,
                         "--junit-xml-path", junit, *cmd, "--junitxml", junit]) == 0
    for names, expected in [(("a", "z"), 1), (("z", "a"), 0)]:
        subset = [*cmd, *(f"test_order.py::test_{name}" for name in names)]
        assert summary_main([*common, "--suite", "unit", "--collection-only", "--out", selected, *subset]) == 0
        assert summary_main(["--vault", str(tmp_path), "--derive-subset-from-full", "--out", "tmp/derived.json",
                             "--full-summary", parent, "--full-collection-manifest", full,
                             "--selection-manifest", selected, "--junit-xml-path", junit]) == expected
        assert (tmp_path / "tmp/derived.json").exists() == (expected == 0)
        assert subprocess.run(subset[1:], cwd=tmp_path, capture_output=True, timeout=30).returncode == expected
    subset = [*cmd, "-k", "test_m"]
    for enabled in (False, True):
        if enabled:
            monkeypatch.setenv("OPTIONAL_TEST", "1")
        assert summary_main([*common, "--collection-only", "--out", selected, *subset]) == 0
        assert summary_main(["--vault", str(tmp_path), "--derive-subset-from-full", "--out", "tmp/optional.json",
                             "--full-summary", parent, "--full-collection-manifest", full,
                             "--selection-manifest", selected, "--junit-xml-path", junit]) == int(enabled)
        assert json.loads((tmp_path / "tmp/optional.json").read_bytes())["counts"]["skipped"] == 1


@pytest.mark.parametrize("startup_hook", [False, True])
def test_derive_nested_fixture_with_opaque_parameter_id(tmp_path: Path, startup_hook: bool) -> None:
    seed_minimal_vault(tmp_path)
    nested = tmp_path / "tests/unit"
    nested.mkdir(parents=True, exist_ok=True)
    conftest = nested / "conftest.py"
    fixture = "import pytest\nvalue = 42\n@pytest.fixture\ndef answer(): return value\n"
    if startup_hook:
        fixture += "def pytest_sessionstart(session):\n    global value\n    value = 0\npytest_sessionstart.llmwiki_probe_safe = True\n"
    conftest.write_text(fixture)
    (nested / "test_nested.py").write_text(
        "import pytest\n@pytest.mark.parametrize('n', [42], ids=[']::part'])\n"
        "def test_nested(n, answer): assert n == answer\n"
    )
    common = ["--vault", str(tmp_path), "--collect-nodeids"]
    launcher = ["--", sys.executable, "-m", "pytest"]
    full = [*common, "--suite", "full"]
    all_ids, subset, junit, report = "tmp/all.json", "tmp/subset.json", "tmp/junit.xml", "tmp/full.json"
    assert summary_main([*full, "--collection-only", "--out", all_ids, *launcher]) == 0
    assert summary_main([*full, "--out", report, "--collection-manifest", all_ids, "--junit-xml-path", junit,
                         *launcher, "--junitxml", junit]) == 0
    selected = [*common, "--suite", "unit", "--collection-only", "--out", subset,
                *launcher, "tests/unit/test_nested.py"]
    assert summary_main(selected) == 0
    derive = ["--vault", str(tmp_path), "--derive-subset-from-full", "--out", "tmp/derived.json",
              "--full-summary", report, "--full-collection-manifest", all_ids, "--selection-manifest", subset,
              "--junit-xml-path", junit]
    if startup_hook:
        assert summary_main(derive) == 1
        assert not (tmp_path / "tmp/derived.json").exists()
        assert summary_main([*common, "--out", "tmp/direct.json", *launcher, "tests/unit/test_nested.py"]) == 1
        return
    assert summary_main(derive) == 0
    assert json.loads((tmp_path / "tmp/derived.json").read_bytes())["counts"]["passed"] == 1
    conftest.write_text(conftest.read_text().replace("42", "43"))
    assert summary_main(selected) == 0
    assert summary_main(derive) == 1


def _derived_fixture(
    vault: Path,
    *,
    junit_xml: bytes | None = None,
    stdout: str = "2 passed in 0.01s",
    policy_path: str | None = None,
) -> tuple[dict, dict, dict, dict]:
    nodeids = [
        "tests/test_sample.py::test_function[value-a]",
        "tests/test_sample.py::TestGroup::test_method[value-b]",
    ]
    test_file = vault / "tests/test_sample.py"
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(
        "import pytest\n"
        "@pytest.mark.report_contract_core\n@pytest.mark.parametrize('value', ['value-a'])\n"
        "def test_function(value): pass\n"
        "class TestGroup:\n    @pytest.mark.parametrize('value', ['value-b'])\n"
        "    def test_method(self, value): pass\n"
    )
    environment, inputs = observe_execution_inputs(vault, [sys.executable, "-m", "pytest"], collect_inputs=True)
    assert inputs is not None and inputs.nodeids == nodeids
    full_manifest = build_collection_manifest(
        vault,
        suite="full-shard-1",
        semantic_command="-m pytest",
        toolchain_fingerprint=toolchain_fingerprint(environment),
        nodeids=nodeids,
        outcome_marks=inputs.outcome_marks,
        selection_kind="full_suite",
        deselected_tests=[],
        deselection_lifecycle=_lifecycle(),
        policy_path=policy_path,
        context=FIXED_CONTEXT,
    )
    digest = {
        "status": "collected",
        "outcome_marks_sha256": inputs.outcome_marks_sha256,
        "command": "python -m pytest --collect-only",
        "nodeid_count": 2,
        "sha256": nodeids_sha256(nodeids),
        "reason": "",
        "manifest_nodeids_sha256": nodeids_sha256(nodeids),
        "manifest_sha256": serialized_report_sha256(full_manifest),
        "source_tree_fingerprint": full_manifest["source_tree_fingerprint"],
        "source_revision": full_manifest["source_revision"],
        "local_corpus_policy": full_manifest["input_fingerprints"].get(
            "local_corpus_policy", "independent" if policy_path else "missing"
        ),
    }
    result = TimedProcessResult(
        args=[sys.executable, "-m", "pytest"],
        returncode=0,
        stdout=stdout,
        stderr="",
        timed_out=False,
        timeout_seconds=30,
        termination_reason="completed",
    )
    full_summary = build_report(
        vault,
        command=[sys.executable, "-m", "pytest"],
        result=result,
        duration_ms=10,
        suite="full-shard-1",
        collect_nodeids=True,
        collect_nodeid_digest=digest,
        policy_path=policy_path,
        context=FIXED_CONTEXT,
    )
    xml = junit_xml if junit_xml is not None else _junit_xml()
    junit_path = "build/release-payloads/full.junit.xml"
    (vault / junit_path).parent.mkdir(parents=True, exist_ok=True)
    (vault / junit_path).write_bytes(xml)
    junit_evidence = parse_junit_testcases(xml, expected_nodeids=nodeids)
    full_summary["evidence_artifacts"] = [
        {
            "kind": "junit_xml",
            "path": junit_path,
            "exists": True,
            "size_bytes": len(xml),
            "sha256": hashlib.sha256(xml).hexdigest(),
            "source": "pytest_junit_xml",
            "observed_count": int(junit_evidence["testcase_count"])
            + int(junit_evidence["subtests_passed"]),
            "consistency_status": "pass",
        }
    ]
    selected_manifest = build_collection_manifest(
        vault,
        suite="report-contract-summary",
        semantic_command="-m pytest -m report_contract_core",
        toolchain_fingerprint=full_summary["toolchain_fingerprint"],
        nodeids=[nodeids[0]],
        outcome_marks={nodeids[0]: inputs.outcome_marks[nodeids[0]]},
        selection_kind="selector_subset",
        deselected_tests=[],
        deselection_lifecycle=_lifecycle(),
        policy_path=policy_path,
        context=FIXED_CONTEXT,
    )
    derived = derive_subset_summary(
        full_summary, junit_evidence, full_manifest, selected_manifest
    )
    return derived, full_summary, full_manifest, selected_manifest


def test_subset_cannot_inherit_a_pass_for_changed_test_bytes(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    _, parent, full, selected = _derived_fixture(tmp_path)
    test_path = selected["nodeids"][0].split("::", 1)[0]
    parent["test_target_fingerprints"] = [{"path": test_path, "sha256": "a" * 64}]
    selected["test_target_fingerprints"] = [{"path": test_path, "sha256": "b" * 64}]
    outcomes = parse_junit_testcases(_junit_xml(), expected_nodeids=full["nodeids"])
    with pytest.raises(ValueError, match="selected collection test file differs"):
        derive_subset_summary(parent, outcomes, full, selected)


def test_full_suite_sidecar_binding_rejects_collection_and_junit_drift(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, _ = _derived_fixture(vault)
    manifest_bytes = f"{json.dumps(full_manifest, ensure_ascii=False, indent=2)}\n".encode()

    counts = validate_full_suite_evidence_bindings(
        full_summary,
        full_manifest,
        collection_bytes=manifest_bytes,
        junit_bytes=_junit_xml(),
    )

    assert counts == {"collection_count": 2, "junit_count": 2}
    reordered = deepcopy(full_summary)
    reordered["input_fingerprints"]["pytest_nodeids"] = ordered_nodeid_digest(full_manifest["nodeids"][::-1])
    with pytest.raises(ValueError, match="order differs"):
        validate_full_suite_evidence_bindings(
            reordered, full_manifest, collection_bytes=manifest_bytes, junit_bytes=_junit_xml(),
        )
    with pytest.raises(ValueError, match="manifest file digest mismatch"):
        validate_full_suite_evidence_bindings(
            full_summary,
            full_manifest,
            collection_bytes=manifest_bytes + b" ",
            junit_bytes=_junit_xml(),
        )
    with pytest.raises(ValueError, match="JUnit digest mismatch"):
        validate_full_suite_evidence_bindings(
            full_summary,
            full_manifest,
            collection_bytes=manifest_bytes,
            junit_bytes=_junit_xml() + b" ",
        )

    wrong_junit = _junit_xml().replace(b"test_function", b"test_other")
    assert wrong_junit != _junit_xml()
    artifact = next(item for item in full_summary["evidence_artifacts"] if item["kind"] == "junit_xml")
    artifact["sha256"] = hashlib.sha256(wrong_junit).hexdigest()
    with pytest.raises(ValueError, match="unmatched_or_extra"):
        validate_full_suite_evidence_bindings(
            full_summary, full_manifest, collection_bytes=manifest_bytes, junit_bytes=wrong_junit,
        )


def test_selected_subset_sums_only_its_parent_subtest_properties(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)

    derived, full_summary, full_manifest, selected_manifest = _derived_fixture(
        vault,
        junit_xml=_junit_xml_with_subtests(),
        stdout="2 passed, 3 subtests passed in 0.01s",
    )

    assert full_summary["counts"]["subtests_passed"] == 3
    assert derived["counts"]["passed"] == 1
    assert derived["counts"]["subtests_passed"] == 2
    assert derived["pytest_marker_deselected_count"] == 0
    assert (
        derived["derivation"]["full_collection_nodeid_count"]
        - derived["derivation"]["selected_collection_nodeid_count"]
        == 1
    )

    mismatched_summary = deepcopy(full_summary)
    mismatched_summary["counts"]["subtests_passed"] = 2
    with pytest.raises(ValueError, match="subtests_passed"):
        derive_subset_summary(
            mismatched_summary,
            parse_junit_testcases(
                _junit_xml_with_subtests(), expected_nodeids=full_manifest["nodeids"]
            ),
            full_manifest,
            selected_manifest,
        )

    drifted_evidence = parse_junit_testcases(
        _junit_xml_with_subtests(), expected_nodeids=full_manifest["nodeids"]
    )
    nodeid_with_two_subtests = next(
        nodeid
        for nodeid, count in drifted_evidence["subtests_passed_by_nodeid"].items()
        if count == 2
    )
    drifted_evidence["subtests_passed_by_nodeid"][nodeid_with_two_subtests] = 1
    with pytest.raises(ValueError, match="subtest accounting does not match"):
        derive_subset_summary(
            full_summary,
            drifted_evidence,
            full_manifest,
            selected_manifest,
        )


def test_collection_manifest_and_derived_summary_are_schema_backed_and_deterministic(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)

    derived, _, full_manifest, _ = _derived_fixture(vault)

    assert (
        validate_with_schema(
            full_manifest,
            load_schema(
                REPO_ROOT / "ops/schemas/test-execution-collection-manifest.schema.json"
            ),
        )
        == []
    )
    assert (
        validate_with_schema(
            derived,
            load_schema(REPO_ROOT / "ops/schemas/test-execution-summary.schema.json"),
        )
        == []
    )
    assert derived["evidence_origin"] == "derived_full_suite"
    assert derived["counts"]["passed"] == 1
    assert derived["pytest_collect_nodeid_digest"]["nodeid_count"] == 1
    assert derived["derivation"]["full_collection_nodeid_count"] == 2
    assert derived["derivation"]["selected_collection_nodeid_count"] == 1


@pytest.mark.parametrize("policy_scope", ["absent", "present", "independent"])
def test_collection_manifest_reference_rejects_input_digest_drift(
    tmp_path: Path, policy_scope: str,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    custom = "ops/policies/custom-policy.yaml" if policy_scope == "independent" else None
    if custom:
        (vault / custom).write_bytes((vault / DEFAULT_POLICY_PATH).read_bytes())
    local = vault / LOCAL_CORPUS_POLICY_PATH
    if policy_scope != "absent":
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    expected_dependency = (
        "independent" if custom else
        "missing" if policy_scope == "absent" else hashlib.sha256(local.read_bytes()).hexdigest()
    )
    schema_name = "test-execution-collection-manifest.schema.json"
    shutil.copyfile(
        REPO_ROOT / "ops/schemas" / schema_name,
        vault / "ops/schemas" / schema_name,
    )
    manifest = build_collection_manifest(
        vault,
        suite="full-shard-1",
        semantic_command="-m pytest",
        toolchain_fingerprint="a" * 16,
        nodeids=["tests/test_sample.py::test_ok"],
        selection_kind="full_suite",
        deselected_tests=[],
        deselection_lifecycle=_lifecycle(),
        policy_path=custom,
        context=FIXED_CONTEXT,
    )
    identity = write_collection_manifest(
        vault, manifest, "build/release-payloads/full.collection.json"
    )
    digest = {
        **identity,
        "nodeid_count": 1,
        "sha256": manifest["nodeids_sha256"],
    }

    assert collection_manifest_reference_is_current(vault, digest) is True
    assert collection_manifest_reference_is_rebindable(vault, digest) is True
    loaded_digest = load_collection_manifest_digest(
        vault,
        identity["manifest_path"],
        expected_suite="full-shard-1",
        expected_semantic_command="-m pytest",
    )
    assert loaded_digest["sha256"] == manifest["nodeids_sha256"]
    assert loaded_digest["manifest_sha256"] == identity["manifest_sha256"]
    assert loaded_digest["local_corpus_policy"] == expected_dependency
    assert identity["local_corpus_policy"] == expected_dependency
    for dependency in {"independent", "missing", "0" * 64} - {expected_dependency}:
        inconsistent = {**digest, "local_corpus_policy": dependency}
        assert not collection_manifest_reference_is_current(vault, inconsistent)
        assert not collection_manifest_reference_is_rebindable(vault, inconsistent)
    legacy_digest = {key: value for key, value in digest.items() if key != "local_corpus_policy"}
    assert collection_manifest_reference_is_current(vault, legacy_digest)

    with pytest.raises(ValueError, match="semantic_command mismatch"):
        load_collection_manifest_digest(
            vault,
            identity["manifest_path"],
            expected_suite="full-shard-1",
            expected_semantic_command="-m pytest -m report_contract_core",
        )
    with pytest.raises(ValueError, match="suite mismatch"):
        load_collection_manifest_digest(
            vault,
            identity["manifest_path"],
            expected_suite="report-contract-summary",
            expected_semantic_command="-m pytest",
        )

    stale_manifest = deepcopy(manifest)
    stale_manifest["source_revision"] = "previous-revision"
    write_collection_manifest(
        vault, stale_manifest, "build/release-payloads/full.collection.json"
    )
    with pytest.raises(ValueError, match="source_revision drift"):
        load_collection_manifest_digest(
            vault,
            identity["manifest_path"],
            expected_suite="full-shard-1",
            expected_semantic_command="-m pytest",
        )
    write_collection_manifest(
        vault, manifest, "build/release-payloads/full.collection.json"
    )

    path = vault / identity["manifest_path"]
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            '"nodeid_count": 1', '"nodeid_count": 2'
        ),
        encoding="utf-8",
    )
    assert collection_manifest_reference_is_current(vault, digest) is False
    assert collection_manifest_reference_is_rebindable(vault, digest) is False


def test_collection_manifest_paths_stay_inside_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    schema_name = "test-execution-collection-manifest.schema.json"
    shutil.copyfile(
        REPO_ROOT / "ops" / "schemas" / schema_name,
        vault / "ops/schemas" / schema_name,
    )
    manifest = build_collection_manifest(
        vault,
        suite="full-shard-1",
        semantic_command="-m pytest",
        toolchain_fingerprint="a" * 16,
        nodeids=["tests/test_sample.py::test_ok"],
        selection_kind="full_suite",
        deselected_tests=[],
        deselection_lifecycle=_lifecycle(),
        context=FIXED_CONTEXT,
    )
    identity = write_collection_manifest(
        vault,
        manifest,
        "build/release-payloads/full.collection.json",
    )
    inside = vault / identity["manifest_path"]

    loaded = load_collection_manifest_digest(
        vault,
        inside,
        expected_suite="full-shard-1",
        expected_semantic_command="-m pytest",
    )
    assert loaded["manifest_path"] == identity["manifest_path"]

    outside = tmp_path / "outside.collection.json"
    outside.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="outside vault"):
        load_collection_manifest_digest(
            vault,
            outside,
            expected_suite="full-shard-1",
            expected_semantic_command="-m pytest",
        )

    symlink = vault / "build/release-payloads/outside.collection.json"
    symlink.symlink_to(outside)
    with pytest.raises(ValueError, match="outside vault"):
        load_collection_manifest_digest(
            vault,
            symlink.relative_to(vault),
            expected_suite="full-shard-1",
            expected_semantic_command="-m pytest",
        )
    escaped_digest = {
        **identity,
        "manifest_path": symlink.relative_to(vault).as_posix(),
        "nodeid_count": manifest["nodeid_count"],
        "sha256": manifest["nodeids_sha256"],
    }
    assert collection_manifest_reference_is_current(vault, escaped_digest) is False
    assert collection_manifest_reference_is_rebindable(vault, escaped_digest) is False


def test_derivation_rejects_parent_and_input_digest_drift(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, selected_manifest = _derived_fixture(vault)
    junit_evidence = parse_junit_testcases(
        _junit_xml(), expected_nodeids=full_manifest["nodeids"]
    )

    drifted = deepcopy(selected_manifest)
    drifted["source_tree_fingerprint"] = "drifted-tree"
    with pytest.raises(ValueError, match="source_tree_fingerprint drift"):
        derive_subset_summary(full_summary, junit_evidence, full_manifest, drifted)

    drifted_junit = deepcopy(junit_evidence)
    drifted_junit["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="JUnit digest drift"):
        derive_subset_summary(
            full_summary, drifted_junit, full_manifest, selected_manifest
        )


def test_derivation_preserves_and_checks_local_policy_inputs(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    (vault / "ops/policies/wiki-maintainer-policy.local.yaml").write_text(
        "schema_version: 1\noverrides: {}\n", encoding="utf-8"
    )
    derived, full_summary, full_manifest, selected_manifest = _derived_fixture(vault)
    expected = full_summary["input_fingerprints"]["local_corpus_policy"]
    assert derived["input_fingerprints"]["local_corpus_policy"] == expected
    junit = parse_junit_testcases(_junit_xml(), expected_nodeids=full_manifest["nodeids"])
    exact = derive_subset_summary(full_summary, junit, full_manifest, selected_manifest["nodeids"])
    assert exact["input_fingerprints"]["local_corpus_policy"] == expected
    for fingerprints in ({}, {"local_corpus_policy": "stale"}):
        drifted = deepcopy(selected_manifest)
        drifted["input_fingerprints"].pop("local_corpus_policy")
        drifted["input_fingerprints"].update(fingerprints)
        with pytest.raises(ValueError, match="local corpus policy drift"):
            derive_subset_summary(full_summary, junit, full_manifest, drifted)


@pytest.mark.parametrize("transition", ["create", "edit", "remove", "unreadable"])
@pytest.mark.parametrize("policy_scope", ["default", "independent", "inherited-selection", "inherited-execution"])
def test_native_derived_evidence_reuse_and_aggregation_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str, policy_scope: str,
) -> None:
    """Carry real collection/JUnit evidence through derivation, reuse and aggregation."""
    collections = Mock(wraps=probe_collected_inputs)
    monkeypatch.setattr("ops.scripts.test.test_execution_command_runtime.probe_collected_inputs", collections)
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / DEFAULT_POLICY_PATH).read_bytes())
    local = tmp_path / LOCAL_CORPUS_POLICY_PATH
    if transition != "create":
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    parent_policy = custom if policy_scope in {"independent", "inherited-selection"} else DEFAULT_POLICY_PATH
    selection_policy = custom if policy_scope in {"independent", "inherited-execution"} else DEFAULT_POLICY_PATH
    independent = policy_scope == "independent"
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\nmarkers =\n    selected: synthetic subset\n", encoding="utf-8",
    )
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_policy_flow.py").write_text(
        "from pathlib import Path\n"
        "import pytest\n"
        "def record_execution():\n"
        "    path = Path('tmp/executions.txt')\n"
        "    path.parent.mkdir(exist_ok=True)\n"
        "    path.write_text(str(int(path.read_text()) + 1) if path.exists() else '1')\n"
        "@pytest.mark.selected\n"
        "def test_selected():\n"
        "    record_execution()\n"
        "def test_other():\n"
        "    record_execution()\n",
        encoding="utf-8",
    )
    git = [
        "git", "-c", "core.hooksPath=disabled-hooks", "-c", "commit.gpgsign=false",
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
    ]
    for args in (["init", "--template="], ["commit", "--allow-empty", "-m", "initial"]):
        subprocess.run([*git, *args], cwd=tmp_path, check=True, capture_output=True, timeout=30)
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command.extend(["--junitprefix", "ci"])
    selected_command = [*command, "-m", "selected"]
    full_path = "ops/reports/native-full.json"
    full_manifest = "ops/reports/native-full.collection.json"
    selected_manifest = "ops/reports/native-selected.collection.json"
    derived_path = "ops/reports/native-derived.json"
    junit_path = "tmp/native-full.junit.xml"
    common = [
        "--vault", str(tmp_path), "--collect-nodeids",
        "--timeout-seconds", "30", "--collect-timeout-seconds", "30",
    ]
    full_args = [*common, "--suite", "full-shard-1", "--policy", parent_policy]
    selected_args = [*common, "--suite", "report-contract-summary", "--policy", selection_policy]
    assert summary_main([
        *full_args, "--collection-only", "--out", full_manifest, "--", *command,
    ]) == 0
    assert summary_main([
        *full_args, "--collection-manifest", full_manifest, "--out", full_path,
        "--junit-xml-path", junit_path, "--", *command, "--junit-xml", junit_path,
    ]) == 0
    assert summary_main([
        *selected_args, "--collection-only", "--out", selected_manifest, "--", *selected_command,
    ]) == 0
    assert summary_main([
        "--vault", str(tmp_path), "--derive-subset-from-full", "--full-summary", full_path,
        "--full-collection-manifest", full_manifest, "--selection-manifest", selected_manifest,
        "--junit-xml-path", junit_path, "--out", derived_path,
    ]) == 0
    stored = tmp_path / derived_path
    original = stored.read_bytes()
    original_mtime = stored.stat().st_mtime_ns
    derived = json.loads(original)
    expected_dependency = (
        "independent" if independent else
        "missing" if transition == "create" else hashlib.sha256(local.read_bytes()).hexdigest()
    )
    assert derived["input_fingerprints"]["local_corpus_policy"] == expected_dependency
    expected_collection_dependency = (
        "independent" if selection_policy == custom else expected_dependency
    )
    assert derived["pytest_collect_nodeid_digest"]["local_corpus_policy"] == expected_collection_dependency
    reuse_args = [
        *common, "--suite", "report-contract-summary", "--policy", parent_policy,
        "--out", derived_path, "--reuse-only",
    ]
    assert summary_main([*reuse_args, "--", *selected_command]) == 0
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime
    subprocess.run(
        [*git, "commit", "--allow-empty", "-m", "same tree"],
        cwd=tmp_path, check=True, capture_output=True, timeout=30,
    )
    assert summary_main([*reuse_args, "--", *selected_command]) == 1
    refresh_args = [*reuse_args, "--refresh-revision-if-same-tree"]
    assert summary_main([*refresh_args, "--", *selected_command]) == 0
    reused = json.loads(stored.read_bytes())
    assert reused["summary_mode"] == "reused"
    assert reused["source_revision"] != derived["source_revision"]
    assert reused["source_tree_fingerprint"] == derived["source_tree_fingerprint"]
    assert reused["input_fingerprints"]["local_corpus_policy"] == expected_dependency
    assert reused["pytest_collect_nodeid_digest"] == derived["pytest_collect_nodeid_digest"]
    assert reused["counts"] == derived["counts"]
    assert summary_main([*reuse_args, "--", *selected_command]) == 0
    aggregate_paths = []
    shard_path = derived_path
    for name in ("aggregate", "nested"):
        report = build_aggregate_report(
            tmp_path, shard_paths=[shard_path], suite="unit", policy_path=custom, context=FIXED_CONTEXT,
        )
        assert report["status"] == "pass"
        assert report["input_fingerprints"]["local_corpus_policy"] == expected_dependency
        shard_path = f"ops/reports/native-{name}.json"
        write_report(tmp_path, report, shard_path)
        aggregate_paths.append(shard_path)
        assert summary_main([
            "--vault", str(tmp_path), "--out", shard_path, "--suite", "unit",
            "--aggregate", "--reuse-only", "--", *selected_command,
        ]) == 0

    original = stored.read_bytes()
    original_mtime = stored.stat().st_mtime_ns
    if transition in {"remove", "unreadable"}:
        local.unlink()
        if transition == "unreadable":
            local.mkdir()
    else:
        local.write_text("schema_version: 1\noverrides: {}\n# changed\n", encoding="utf-8")
    assert summary_main([*reuse_args, "--", *selected_command]) == (0 if independent else 1)
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime
    assert summary_main([*refresh_args, "--", *selected_command]) == (0 if independent else 1)
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime
    for path in aggregate_paths:
        aggregate = tmp_path / path
        before = aggregate.read_bytes()
        before_mtime = aggregate.stat().st_mtime_ns
        assert summary_main([
            "--vault", str(tmp_path), "--out", path, "--suite", "unit",
            "--aggregate", "--reuse-only", "--", *selected_command,
        ]) == (0 if independent else 1)
        assert aggregate.read_bytes() == before
        assert aggregate.stat().st_mtime_ns == before_mtime
    # Reuse verifies collection inputs without executing the selected tests.
    assert (tmp_path / "tmp/executions.txt").read_text() == "2"
    assert collections.call_count > 3


@pytest.mark.parametrize("custom_policy", [False, True], ids=["default", "custom"])
def test_unbound_derived_collection_digest_requires_regeneration(
    tmp_path: Path, custom_policy: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    policy_path = "ops/policies/custom-policy.yaml" if custom_policy else DEFAULT_POLICY_PATH
    if custom_policy:
        (tmp_path / policy_path).write_bytes((tmp_path / DEFAULT_POLICY_PATH).read_bytes())
    derived, _, _, _ = _derived_fixture(tmp_path, policy_path=policy_path)
    derived["pytest_collect_nodeid_digest"].pop("local_corpus_policy", None)
    relative_path = "ops/reports/unbound-derived.json"
    write_report(tmp_path, derived, relative_path)
    stored = tmp_path / relative_path
    original = stored.read_bytes()
    original_mtime = stored.stat().st_mtime_ns
    with pytest.raises(ValueError, match="missing binding"):
        summary_main([
            "--vault", str(tmp_path), "--policy", policy_path, "--out", relative_path,
            "--suite", "report-contract-summary", "--collect-nodeids", "--reuse-only",
            "--refresh-revision-if-same-tree", "--",
            sys.executable, "-m", "pytest", "-m", "report_contract_core",
        ])
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime


@pytest.mark.parametrize("transition", ["create", "edit", "remove"])
@pytest.mark.parametrize("selection", ["manifest", "nodeids"])
@pytest.mark.parametrize("custom_policy", [False, True], ids=["default", "custom"])
def test_derived_summary_freshness_tracks_parent_policy_scope(
    tmp_path: Path, transition: str, selection: str, custom_policy: bool
) -> None:
    seed_minimal_vault(tmp_path)
    policy_path = "ops/policies/custom-policy.yaml" if custom_policy else None
    if policy_path:
        (tmp_path / policy_path).write_bytes((tmp_path / DEFAULT_POLICY_PATH).read_bytes())
    policy, _ = load_policy(tmp_path)
    if transition != "create":
        write_local_corpus_policy(tmp_path, policy)
    derived, parent, full_manifest, selected_manifest = _derived_fixture(
        tmp_path, policy_path=policy_path
    )
    if selection == "nodeids":
        derived = derive_subset_summary(
            parent,
            parse_junit_testcases(_junit_xml(), expected_nodeids=full_manifest["nodeids"]),
            full_manifest,
            selected_manifest["nodeids"],
        )
    assert (
        derived["pytest_collect_nodeid_digest"]["local_corpus_policy"]
        == derived["input_fingerprints"]["local_corpus_policy"]
    )
    relative_path = "ops/reports/test-execution-summary-report-contract-derived.json"
    write_report(tmp_path, derived, relative_path)
    before = build_freshness_report(
        tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness"
    )
    record = next(row for row in before["artifact_records"] if row["path"] == relative_path)
    assert record["schema_validation_status"] == "pass"
    assert record["currentness_status"] == "current"

    if transition == "remove":
        (tmp_path / LOCAL_CORPUS_POLICY_PATH).unlink()
    else:
        policy["page_shape"]["special_page_required_sections"]["system/system-index.md"].append(
            "Synthetic required section"
        )
        write_local_corpus_policy(tmp_path, policy)
    after = build_freshness_report(
        tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness"
    )
    record = next(row for row in after["artifact_records"] if row["path"] == relative_path)
    assert record["schema_validation_status"] == "pass"
    assert record["source_tree_fingerprint_status"] == "current"
    assert record["currentness_status"] == ("current" if custom_policy else "stale")
    assert record["input_fingerprint_mismatch_keys"] == (
        [] if custom_policy else ["local_corpus_policy"]
    )
    assert after["summary"]["stale_artifact_count"] == (0 if custom_policy else 1)
    if not custom_policy:
        assert record["recommended_next_action"] == "regenerate_canonical_report"
        assert record["safe_to_backfill"] is False
    refreshed, _, _, _ = _derived_fixture(tmp_path, policy_path=policy_path)
    write_report(tmp_path, refreshed, relative_path)
    current = build_freshness_report(
        tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness"
    )
    record = next(row for row in current["artifact_records"] if row["path"] == relative_path)
    assert record["currentness_status"] == "current"
    assert record["input_fingerprint_mismatch_keys"] == []
    assert current["summary"]["stale_artifact_count"] == 0


@pytest.mark.parametrize("transition", ["create", "edit", "remove"])
@pytest.mark.parametrize("selection", ["manifest", "nodeids"])
def test_derived_custom_aggregate_retains_default_shard_dependency(
    tmp_path: Path, transition: str, selection: str
) -> None:
    seed_minimal_vault(tmp_path)
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / DEFAULT_POLICY_PATH).read_bytes())
    local = tmp_path / LOCAL_CORPUS_POLICY_PATH
    if transition != "create":
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    _, parent, full_manifest, selected_manifest = _derived_fixture(tmp_path)
    shard_path = "ops/reports/full-shard.json"
    write_report(tmp_path, parent, shard_path)
    aggregate = build_aggregate_report(
        tmp_path, shard_paths=[shard_path], suite="full", policy_path=custom, context=FIXED_CONTEXT
    )
    assert aggregate["status"] == "pass"
    assert aggregate["represents_full_suite"] is True
    selected = selected_manifest if selection == "manifest" else selected_manifest["nodeids"]
    derived = derive_subset_summary(
        aggregate, parse_junit_testcases(_junit_xml(), expected_nodeids=full_manifest["nodeids"]),
        full_manifest, selected,
    )
    relative_path = "ops/reports/derived-custom-aggregate.json"
    write_report(tmp_path, derived, relative_path)
    before = build_freshness_report(tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness")
    record = next(row for row in before["artifact_records"] if row["path"] == relative_path)
    assert record["currentness_status"] == "current"
    if transition == "remove":
        local.unlink()
    else:
        local.write_text("schema_version: 1\noverrides: {}\n# changed\n", encoding="utf-8")
    after = build_freshness_report(tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness")
    record = next(row for row in after["artifact_records"] if row["path"] == relative_path)
    assert record["schema_validation_status"] == "pass"
    assert record["source_tree_fingerprint_status"] == "current"
    assert record["currentness_status"] == "stale"
    assert record["input_fingerprint_mismatch_keys"] == ["local_corpus_policy"]


@pytest.mark.parametrize("transition", ["create", "edit", "remove"])
def test_derived_custom_summary_retains_default_selector_dependency(
    tmp_path: Path, transition: str
) -> None:
    seed_minimal_vault(tmp_path)
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / DEFAULT_POLICY_PATH).read_bytes())
    local = tmp_path / LOCAL_CORPUS_POLICY_PATH
    if transition != "create":
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    _, parent, full_manifest, custom_selection = _derived_fixture(tmp_path, policy_path=custom)
    selected = build_collection_manifest(
        tmp_path, suite=custom_selection["suite"],
        toolchain_fingerprint=parent["toolchain_fingerprint"],
        semantic_command=custom_selection["semantic_command"], nodeids=custom_selection["nodeids"],
        outcome_marks=custom_selection["outcome_marks"],
        selection_kind="selector_subset", deselected_tests=[],
        deselection_lifecycle=_lifecycle(), context=FIXED_CONTEXT,
    )
    derived = derive_subset_summary(
        parent, parse_junit_testcases(_junit_xml(), expected_nodeids=full_manifest["nodeids"]),
        full_manifest, selected,
    )
    relative_path = "ops/reports/derived-custom-selection.json"
    write_report(tmp_path, derived, relative_path)
    if transition == "remove":
        local.unlink()
    else:
        local.write_text("schema_version: 1\noverrides: {}\n# changed\n", encoding="utf-8")
    freshness = build_freshness_report(tmp_path, context=FIXED_CONTEXT, mtime_source="embedded_currentness")
    record = next(row for row in freshness["artifact_records"] if row["path"] == relative_path)
    assert record["schema_validation_status"] == "pass"
    assert record["source_tree_fingerprint_status"] == "current"
    assert record["currentness_status"] == "stale"


def test_derivation_fails_closed_across_authority_boundaries(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, selected_manifest = _derived_fixture(vault)
    junit_evidence = parse_junit_testcases(
        _junit_xml(), expected_nodeids=full_manifest["nodeids"]
    )

    parent_drift = deepcopy(full_summary)
    parent_drift["pytest_collect_nodeid_digest"]["manifest_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="manifest file digest mismatch"):
        derive_subset_summary(
            parent_drift, junit_evidence, full_manifest, selected_manifest
        )

    revision_drift = deepcopy(selected_manifest)
    revision_drift["source_revision"] = "different-revision"
    with pytest.raises(ValueError, match="source_revision drift"):
        derive_subset_summary(
            full_summary, junit_evidence, full_manifest, revision_drift
        )

    outcome_drift = deepcopy(junit_evidence)
    outcome_drift["outcomes"].pop(next(iter(outcome_drift["outcomes"])))
    with pytest.raises(ValueError, match="do not exactly match"):
        derive_subset_summary(
            full_summary, outcome_drift, full_manifest, selected_manifest
        )

    with pytest.raises(ValueError, match="not a subset"):
        derive_subset_summary(
            full_summary,
            junit_evidence,
            full_manifest,
            ["tests/test_outside.py::test_not_collected"],
        )

    deselection_overcount = deepcopy(selected_manifest)
    deselection_overcount["deselected_tests"] = [{"nodeid": "one"}, {"nodeid": "two"}]
    with pytest.raises(ValueError, match="deselection metadata exceeds"):
        derive_subset_summary(
            full_summary,
            junit_evidence,
            full_manifest,
            deselection_overcount,
        )


def test_pure_derivation_api_accepts_exact_selected_nodeids(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, _ = _derived_fixture(vault)
    junit_evidence = parse_junit_testcases(
        _junit_xml(), expected_nodeids=full_manifest["nodeids"]
    )

    derived = derive_subset_summary(
        full_summary,
        junit_evidence,
        full_manifest,
        ["tests/test_sample.py::test_function[value-a]"],
    )

    assert derived["pytest_collect_nodeid_digest"]["nodeid_count"] == 1
    assert derived["semantic_command"].startswith("exact-nodeid-selection:")


def test_derived_summary_uses_selected_manifest_suite(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, selected_manifest = _derived_fixture(vault)
    selected_manifest["suite"] = "public"

    derived = derive_subset_summary(
        full_summary,
        parse_junit_testcases(
            _junit_xml(), expected_nodeids=full_manifest["nodeids"]
        ),
        full_manifest,
        selected_manifest,
    )

    assert derived["suite"] == "public"
    assert derived["suite_scope"] == "public_contract"
    assert derived["not_full_suite_reason"] == (
        "derived public subset of exact full-suite evidence"
    )


def test_direct_parity_is_exact_for_status_counts_nodeids_and_deselection(
    tmp_path: Path,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    _, full_summary, full_manifest, selected_manifest = _derived_fixture(vault)
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-m",
        "report_contract_core",
    ]
    direct = build_report(
        vault,
        command=command,
        result=TimedProcessResult(
            args=command,
            returncode=0,
            stdout="1 passed in 0.01s",
            stderr="",
            timed_out=False,
            timeout_seconds=30,
            termination_reason="completed",
        ),
        duration_ms=10,
        suite="report-contract-summary",
        collect_nodeids=True,
        collect_nodeid_digest={
            "status": "collected",
            "command": "python -m pytest --collect-only",
            "nodeid_count": selected_manifest["nodeid_count"],
            "sha256": selected_manifest["nodeids_sha256"],
            "outcome_marks_sha256": selected_manifest["input_fingerprints"]["pytest_outcome_marks"],
            "reason": "",
        },
        context=FIXED_CONTEXT,
    )
    selected_manifest = build_collection_manifest(
        vault,
        suite="report-contract-summary",
        semantic_command=selected_manifest["semantic_command"],
        toolchain_fingerprint=direct["toolchain_fingerprint"],
        nodeids=selected_manifest["nodeids"],
        outcome_marks=selected_manifest["outcome_marks"],
        selection_kind="selector_subset",
        deselected_tests=direct["deselected_tests"],
        deselection_lifecycle=direct["deselection_lifecycle"],
        context=FIXED_CONTEXT,
    )
    derived = derive_subset_summary(
        full_summary,
        parse_junit_testcases(
            _junit_xml(), expected_nodeids=full_manifest["nodeids"]
        ),
        full_manifest,
        selected_manifest,
    )

    assert direct["pytest_marker_deselected_count"] == 0
    assert derived["pytest_marker_deselected_count"] == 0
    direct_parity = subset_summary_parity(derived, direct)
    assert direct_parity["status"] == "pass", direct_parity

    observed_deselection = deepcopy(direct)
    observed_deselection["pytest_marker_deselected_count"] = 1
    parity = subset_summary_parity(derived, observed_deselection)
    assert parity["status"] == "fail"
    assert (
        "derived/direct parity mismatch: pytest_marker_deselected_count"
        in parity["blockers"]
    )
