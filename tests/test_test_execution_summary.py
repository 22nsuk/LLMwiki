from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import hypothesis.strategies as st
import pytest
from hypothesis import given

from ops.scripts.core.artifact_envelope_runtime import local_corpus_policy_is_current
from ops.scripts.core.artifact_freshness_runtime import (
    build_report as build_freshness_report,
)
from ops.scripts.core.command_runtime import CommandHeartbeat, TimedProcessResult
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_constants_runtime import TEST_EXECUTION_SUMMARY_SCHEMA_PATH
from ops.scripts.core.schema_runtime import load_schema, validate_with_schema
from ops.scripts.test.test_execution_aggregate_runtime import (
    reusable_aggregate_summary_diagnostics,
)
from ops.scripts.test.test_execution_command_runtime import (
    CollectedInputs,
    _PytestRuntime,
    execute_test_command,
    probe_collected_inputs,
)
from ops.scripts.test.test_execution_derivation_runtime import (
    build_collection_manifest,
    collection_manifest_reference_is_current,
    collection_manifest_reference_is_rebindable,
    load_collection_manifest_digest,
    rebind_collection_manifest_reference,
    write_collection_manifest,
)
from ops.scripts.test.test_execution_summary import (
    REUSE_MISMATCH_COMMAND_IDENTITY,
    REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
    REUSE_MISMATCH_MISSING_SUMMARY,
    REUSE_MISMATCH_SOURCE_REVISION,
    REUSE_MISMATCH_SOURCE_TREE,
    build_aggregate_report,
    build_report,
    build_reused_report,
    classify_interpreter_path,
    classify_status,
    collect_pytest_nodeid_digest,
    main as summary_main,
    parse_pytest_counts,
    resolve_pytest_target_paths,
    reusable_summary_is_current,
    reuse_currentness_diagnostics,
    reuse_currentness_diagnostics_from_state,
    semantic_command,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]

REPO_ROOT = Path(__file__).resolve().parents[1]


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation requires Windows privileges")
        raise


def _result(
    *,
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    timed_out: bool = False,
    termination_reason: str = "completed",
) -> TimedProcessResult:
    return TimedProcessResult(
        args=["python", "-m", "pytest"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        timeout_seconds=30,
        termination_reason=termination_reason,
    )


def _passing_execution(command: list[str], *, cwd: Path, stdout: str, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs]:
    # A successful pytest execution always supplies its collection observation.
    inputs = probe_collected_inputs(cwd, command, kwargs.get("timeout_seconds", 30))
    assert inputs is not None
    return _result(returncode=0, stdout=stdout), inputs


def _fixed_context() -> RuntimeContext:
    return RuntimeContext(
        display_timezone=dt.UTC,
        clock=lambda: dt.datetime(2026, 4, 29, 0, 0, tzinfo=dt.UTC),
    )


@pytest.mark.parametrize("mutation", ["none", "missing", "swapped"])
def test_aggregate_checks_artifacts_against_their_own_shard_counts(tmp_path: Path, mutation: str) -> None:
    from ops.scripts.test.test_execution_evidence_runtime import junit_artifact_identity

    seed_minimal_vault(tmp_path)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    paths = []
    for index, count in enumerate((2, 3)):
        junit_path = f"tmp/shard-{index}.xml"
        (tmp_path / junit_path).write_text(f'<testsuite tests="{count}"/>', encoding="utf-8")
        report = build_report(
            tmp_path, command=["python", "-m", "pytest"], suite="full", duration_ms=1,
            result=_result(returncode=0, stdout=f"{count} passed"), context=_fixed_context(),
            collect_nodeid_digest={"status": "collected", "command": "python -m pytest --collect-only",
                                  "nodeid_count": count, "sha256": str(index) * 64, "reason": ""},
            evidence_artifacts=[junit_artifact_identity(tmp_path, junit_path, counts={"passed": count})],
        )
        assert report["status"] == "pass"
        path = f"tmp/shard-{index}.json"
        (tmp_path / path).write_text(json.dumps(report), encoding="utf-8")
        paths.append(path)
    if mutation == "missing":
        (tmp_path / "tmp/shard-0.xml").unlink()
    elif mutation == "swapped":
        # The total still matches; each individual shard must match as well.
        (tmp_path / "tmp/shard-0.xml").write_text('<testsuite tests="3"/>', encoding="utf-8")
        (tmp_path / "tmp/shard-1.xml").write_text('<testsuite tests="2"/>', encoding="utf-8")
    out = "tmp/aggregate.json"
    assert summary_main([
        "--vault", str(tmp_path), "--suite", "full", "--out", out,
        *[arg for path in paths for arg in ("--aggregate-from", path)],
    ]) == (0 if mutation == "none" else 1)
    aggregate = json.loads((tmp_path / out).read_text(encoding="utf-8"))
    assert aggregate["counts"]["passed"] == 5
    assert aggregate["represents_full_suite"] is (mutation == "none")
    assert aggregate["evidence_artifact_consistency"]["status"] == ("pass" if mutation == "none" else "fail")
    nested = build_aggregate_report(tmp_path, shard_paths=[out], suite="full", context=_fixed_context())
    assert nested["status"] == aggregate["status"]
    assert nested["evidence_artifact_consistency"] == aggregate["evidence_artifact_consistency"]
    if mutation == "none":
        assert reusable_aggregate_summary_diagnostics(tmp_path, out, suite="full")["reusable"]
        shard_path = tmp_path / paths[0]
        original = shard_path.read_bytes()
        # An overwritten shard cannot redefine the counts behind a cached aggregate.
        overwritten = json.loads(original)
        overwritten["counts"]["passed"] = 3
        shard_path.write_text(json.dumps(overwritten), encoding="utf-8")
        assert not reusable_aggregate_summary_diagnostics(tmp_path, out, suite="full")["reusable"]
        shard_path.write_bytes(original)
        (tmp_path / "tmp/shard-0.xml").unlink()
        assert not reusable_aggregate_summary_diagnostics(tmp_path, out, suite="full")["reusable"]
        assert build_aggregate_report(
            tmp_path, shard_paths=[out], suite="full", context=_fixed_context(),
        )["status"] == "fail"


@pytest.mark.parametrize("mutation", ["none", "missing", "count"])
@pytest.mark.parametrize("mode", ["rerun", "reuse-only", "rebind-only"])
def test_reuse_rechecks_current_artifacts_before_skipping_execution(
    tmp_path: Path, mutation: str, mode: str,
) -> None:
    from ops.scripts.test.test_execution_evidence_runtime import junit_artifact_identity

    seed_minimal_vault(tmp_path)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    junit_path = "tmp/cached.xml"
    junit = tmp_path / junit_path
    junit.write_text('<testsuite tests="2"/>', encoding="utf-8")
    command = [sys.executable, "-m", "pytest"]
    existing = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1, context=_fixed_context(),
        result=_result(returncode=0, stdout="2 passed"),
        evidence_artifacts=[junit_artifact_identity(tmp_path, junit_path, counts={"passed": 2})],
    )
    cache = tmp_path / "tmp/cached.json"
    cache.write_text(json.dumps(existing), encoding="utf-8")
    cache_bytes = cache.read_bytes()
    if mutation == "missing":
        junit.unlink()
    elif mutation == "count":
        junit.write_text('<testsuite tests="1"/>', encoding="utf-8")
    flags = ["--reuse-if-current"]
    if mode != "rerun":
        flags.append("--reuse-only")
    if mode == "rebind-only":
        flags.append("--refresh-revision-if-same-tree")
    out = tmp_path / "tmp/reused.json"
    with patch("ops.scripts.test.test_execution_summary.execute_test_command",
               side_effect=partial(_passing_execution, stdout="2 passed")) as run:
        result = summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--reuse-from", str(cache),
            "--out", str(out), *flags, "--", *command,
        ])
    stale = mutation != "none"
    assert result == (1 if stale and mode != "rerun" else 0)
    assert run.call_count == int(stale and mode == "rerun")
    assert cache.read_bytes() == cache_bytes
    if stale and mode != "rerun":
        assert not out.exists()
    elif mode != "reuse-only":
        report = json.loads(out.read_text(encoding="utf-8"))
        assert report["status"] == "pass"
        assert (report.get("summary_mode") == "reused") is (not stale)


def test_reuse_returns_failure_if_artifact_changes_after_currentness_check(tmp_path: Path) -> None:
    from ops.scripts.test.test_execution_evidence_runtime import junit_artifact_identity

    seed_minimal_vault(tmp_path)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    junit = tmp_path / "tmp/cached.xml"
    junit.write_text('<testsuite tests="2"/>', encoding="utf-8")
    command = [sys.executable, "-m", "pytest"]
    existing = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1, context=_fixed_context(),
        result=_result(returncode=0, stdout="2 passed"),
        evidence_artifacts=[junit_artifact_identity(tmp_path, junit, counts={"passed": 2})],
    )
    cache = tmp_path / "tmp/cached.json"
    cache.write_text(json.dumps(existing), encoding="utf-8")

    def change_after_check(*args, **kwargs):
        junit.unlink()
        return build_reused_report(*args, **kwargs)

    # Keep the real admission and report construction; alter only their ordering boundary.
    with patch("ops.scripts.test.test_execution_summary.build_reused_report", side_effect=change_after_check):
        assert summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--reuse-if-current",
            "--reuse-from", str(cache), "--out", "tmp/reused.json", "--", *command,
        ]) == 1
    report = json.loads((tmp_path / "tmp/reused.json").read_text(encoding="utf-8"))
    assert report["status"] == "fail"


@pytest.mark.parametrize("selection", [
    ["--cache-clear", "tests/test_selected.py"],
    ["-ktest_selected"],
    ["-k=test_selected"],
    ["--ignore", "tests/test_unselected.py"],
])
def test_partial_execution_cannot_become_full_suite_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: list[str],
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_selected.py").write_text("def test_selected():\n    assert True\n", encoding="utf-8")
    (tests / "test_unselected.py").write_text("def test_other():\n    assert False\n", encoding="utf-8")
    command = [sys.executable, "-m", "pytest", *selection, "-q"]
    out = "tmp/subset.json"
    assert summary_main([
        "--vault", str(tmp_path), "--suite", "full", "--collect-nodeids",
        "--out", out, "--", *command,
    ]) == 0
    report = json.loads((tmp_path / out).read_text(encoding="utf-8"))
    assert report["counts"]["passed"] == 1
    assert report["represents_full_suite"] is False
    assert report["pytest_collect_nodeid_digest"]["nodeid_count"] == 1
    assert report["pytest_collect_nodeid_digest"]["sha256"] == hashlib.sha256(
        b"tests/test_selected.py::test_selected\n"
    ).hexdigest()
    assert report["nodeid_outcome_consistency"]["status"] == "pass"
    aggregate = build_aggregate_report(tmp_path, shard_paths=[out], suite="full", context=_fixed_context())
    assert aggregate["represents_full_suite"] is False


@pytest.mark.parametrize("source", ["ini", "self-overriding-ini", "environment", "cli", "config-file"])
def test_discovery_override_cannot_certify_full_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_green.py").write_text("def test_green(): pass\n")
    (tmp_path / "test_red.py").write_text("def test_red(): assert False\n")
    override = ["-o", "python_files=test_green.py"]
    if source in {"ini", "self-overriding-ini"}:
        if source == "self-overriding-ini":
            override.extend(["-o", "addopts="])
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = " + " ".join(override) + "\n")
    elif source == "config-file":
        (tmp_path / "quick.ini").write_text("[pytest]\npython_files = test_green.py\n")
        monkeypatch.setenv("PYTEST_ADDOPTS", "-c quick.ini")
    elif source == "environment":
        monkeypatch.setenv("PYTEST_ADDOPTS", " ".join(override))
    command = ["--", sys.executable, "-m", "pytest", *(override if source == "cli" else [])]
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    manifest = "tmp/collection.json"
    assert summary_main([*args, "--out", manifest, "--collection-only", *command]) == 0
    assert json.loads((tmp_path / manifest).read_bytes())["selection_kind"] == "selector_subset"
    # Older pytest does not apply discovery overrides originating in ini addopts.
    direct = subprocess.run(command[1:], cwd=tmp_path, capture_output=True, timeout=30)
    assert direct.returncode in {0, 1}
    assert summary_main([*args, "--out", "tmp/run.json", "--collection-manifest", manifest, *command]) == direct.returncode
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["counts"]["passed"] == 1
    assert report["counts"]["failed"] == direct.returncode
    assert not report["represents_full_suite"]


def test_configured_collectonly_cannot_supply_execution_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_red.py").write_text("def test_red(): assert False\n")
    (tmp_path / "conftest.py").write_text(
        "import os\ndef pytest_configure(config):\n"
        "    if os.getenv('COLLECT_TESTS'): config.option.collectonly = True\n"
        "pytest_configure.llmwiki_probe_safe = True\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    monkeypatch.setenv("COLLECT_TESTS", "1")
    assert summary_main([*args, *command]) == 0
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["status"] == "pass" and not any(report["counts"].values())
    assert not report["represents_full_suite"]
    assert summary_main([*args, "--reuse-only", *command]) == 1
    monkeypatch.delenv("COLLECT_TESTS")
    assert summary_main([*args, "--reuse-if-current", *command]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


def test_clearing_configured_doctests_cannot_certify_full_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --doctest-modules\n")
    (tmp_path / "test_case.py").write_text('"""Example.\n\n>>> 1 + 1\n3\n"""\ndef test_ok(): pass\n')
    command = ["--", sys.executable, "-m", "pytest"]
    args = ["--vault", str(tmp_path), "--suite", "full"]
    assert summary_main([*args, "--out", "tmp/default.json", *command]) == 1
    assert json.loads((tmp_path / "tmp/default.json").read_bytes())["counts"]["failed"] == 1
    command += ["-o", "addopts="]
    manifest, run, xml = "tmp/manifest.json", "tmp/run.json", "tmp/results.xml"
    assert summary_main([*args, "--collect-nodeids", "--collection-only", "--out", manifest, *command]) == 0
    assert summary_main([*args, "--collect-nodeids", "--collection-manifest", manifest, "--out", run,
                         "--junit-xml-path", xml, *command, "--junitxml", xml]) == 0
    assert json.loads((tmp_path / manifest).read_bytes())["selection_kind"] == "selector_subset"
    report = json.loads((tmp_path / run).read_bytes())
    assert report["counts"]["passed"] == 1 and not report["represents_full_suite"]
    assert summary_main([*args, "--validate-full-suite-sidecars", "--full-summary", run,
                         "--full-collection-manifest", manifest, "--junit-xml-path", xml]) == 1


def test_cached_manifest_rechecks_last_failed_node_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_pair.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    cache = tmp_path / ".pytest_cache/v/cache/lastfailed"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"test_pair.py::test_one": True}))
    args = ["--vault", str(tmp_path), "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest", "--lf"]
    manifest = "tmp/collection.json"
    assert summary_main([*args, "--out", manifest, "--collection-only", *command]) == 0
    cache.write_text(json.dumps({"test_pair.py::test_two": True}))
    with pytest.raises(ValueError, match="collection changed the selected node IDs"):
        summary_main([*args, "--out", "tmp/run.json", "--collection-manifest", manifest, *command])
    assert not (tmp_path / "tmp/run.json").exists()


def test_last_failed_cache_change_requires_new_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --lf\n")
    (tmp_path / "test_pair.py").write_text("def test_green(): pass\ndef test_red(): assert False\n")
    cache = tmp_path / ".pytest_cache/v/cache/lastfailed"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"test_pair.py::test_green": True}))
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, *command]) == 0
    out = tmp_path / "tmp/run.json"
    passing = out.read_bytes()
    assert json.loads(passing)["counts"]["passed"] == 1
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert out.read_bytes() == passing
    assert summary_main([*args, "--reuse-if-current", *command]) == 1
    report = json.loads(out.read_bytes())
    assert report["counts"]["failed"] == 1
    assert report["pytest_collect_nodeid_digest"]["nodeid_count"] == 2


@pytest.mark.parametrize("distributed", [False, True], ids=["serial", "xdist"])
def test_changed_parameter_ids_invalidate_direct_and_aggregate_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("TEST_CASE", "good")
    (tmp_path / "test_dynamic.py").write_text(
        "import os, pytest\n@pytest.mark.parametrize('case', [os.environ['TEST_CASE']])\n"
        "def test_case(case): assert case == 'good'\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "unit"]
    direct = [*args, "--collect-nodeids", "--out", "tmp/run.json"]
    agg = [*args, "--out", "tmp/aggregate.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        command += ["-p", "xdist.plugin", "-n", "2"]
    assert summary_main([*direct, *command]) == 0
    assert summary_main([*agg, "--aggregate-from", "tmp/run.json", *command]) == 0
    for case, expected in [("good", 0), ("bad", 1)]:
        monkeypatch.setenv("TEST_CASE", case)
        assert summary_main([*direct, "--reuse-only", *command]) == expected
        assert summary_main([*agg, "--aggregate", "--reuse-only", *command]) == expected
    assert summary_main([*direct, "--reuse-if-current", *command]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("setting", ["parameter", "shared_parameter", "indirect", "param_index", "filterwarnings", "usefixtures", "fixture_order", "fixture_scope", "fixture_function", "fixture_factory", "shared_capture", "test_factory", "test_alias"])
def test_item_settings_with_stable_ids_invalidate_full_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("CASE_ENABLED", "yes")
    if setting == "fixture_scope":
        (tmp_path / "conftest.py").write_text(
            "import os, pytest\ndef scope(**kwargs): return 'function' if os.environ['CASE_ENABLED'] == 'yes' else 'session'\n"
            "@pytest.fixture(scope=scope)\ndef values(): return []\n"
        )
    if setting == "fixture_function":
        (tmp_path / "conftest.py").write_text(
            "import os, pytest\ndef live(): return True\ndef offline(): return False\n"
            "database = pytest.fixture(live if os.environ['CASE_ENABLED'] == 'yes' else offline)\n"
        )
    if setting == "param_index":
        (tmp_path / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items): items.sort(key=lambda item: item.nodeid)\n"
            "pytest_collection_modifyitems.llmwiki_probe_safe = True\n"
        )
    source = {
        "test_alias": (
            "def passing(): pass\ndef failing(): assert False\n"
            "test_case = passing if enabled else failing\n"
        ),
        "test_factory": (
            "def make_case(result):\n    def case(): assert result\n    return case\n"
            "test_case = make_case(enabled)\n"
        ),
        "param_index": (
            "@pytest.fixture(params=[0, 1] if enabled else [1, 0])\n"
            "def value(request): return request.param, request.param_index\n"
            "def test_case(value): assert value[0] == value[1]\n"
        ),
        "parameter": (
            "def pytest_generate_tests(metafunc):\n"
            "    metafunc.parametrize('value', [{'enabled': enabled}], ids=['case'])\npytest_generate_tests.llmwiki_probe_safe = True\n"
            "def test_case(value): assert value['enabled']\n"
        ),
        "shared_parameter": (
            "first = []\nsecond = [] if enabled else first\n"
            "@pytest.mark.parametrize('case', [{'values': first}, {'values': second}], ids=['first', 'second'])\n"
            "def test_case(case):\n    assert case['values'] == []\n    case['values'].append('used')\n"
        ),
        "indirect": (
            "@pytest.fixture\ndef value(request): return request.param + 1\n"
            "def pytest_generate_tests(metafunc):\n"
            "    metafunc.parametrize('value', [1], indirect=not enabled)\npytest_generate_tests.llmwiki_probe_safe = True\n"
            "def test_case(value): assert value == 1\n"
        ),
        "usefixtures": (
            "@pytest.fixture\ndef standard(): pass\n"
            "@pytest.fixture\ndef verify(): pytest.fail('verification failed')\n"
            "@pytest.mark.usefixtures('standard' if enabled else 'verify')\ndef test_case(): pass\n"
        ),
        "fixture_function": "def test_case(database): assert database\n",
        "fixture_factory": (
            "def make_fixture(mode):\n"
            "    @pytest.fixture\n    def database(): return mode\n"
            "    return database\n"
            "database = make_fixture(enabled)\ndef test_case(database): assert database\n"
        ),
        "shared_capture": (
            "def make_fixture(values):\n"
            "    @pytest.fixture\n    def fixture(): return values\n"
            "    return fixture\n"
            "values = []\nfirst = make_fixture(values)\nsecond = make_fixture([] if enabled else values)\n"
            "def test_case(first, second):\n    first.append(1)\n    assert not second\n"
        ),
        "fixture_scope": (
            "@pytest.fixture\ndef values(values): return values\n"
            "def test_first(values): values.append(1)\n"
            "def test_case(values): assert not values\n"
        ),
        "fixture_order": (
            "seen = []\n@pytest.fixture\ndef first(): seen.append(1)\n"
            "@pytest.fixture\ndef second(): seen.append(2)\n"
            "@pytest.mark.usefixtures(*(('first', 'second') if enabled else ('second', 'first')))\n"
            "def test_case(): assert seen == [1, 2]\n"
        ),
        "filterwarnings": (
            "@pytest.mark.filterwarnings(('ignore' if enabled else 'error') + '::UserWarning')\n"
            "def test_case(): warnings.warn('case', UserWarning)\n"
        ),
    }[setting]
    (tmp_path / "test_case.py").write_text(
        "import os, pytest, warnings\nenabled = os.environ['CASE_ENABLED'] == 'yes'\n" + source
    )
    common = ["--vault", str(tmp_path), "--suite", "full"]
    manifest, junit = "tmp/manifest.json", "tmp/result.xml"
    direct = [*common, "--out", "tmp/run.json"]
    agg = [*common, "--out", "tmp/aggregate.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*common, "--collection-only", "--collect-nodeids", "--out", manifest, *cmd]) == 0
    expected_id = {"parameter": "[case]", "indirect": "[1]"}.get(setting, "")
    nodeids = [f"test_case.py::test_case{expected_id}"]
    if setting == "fixture_scope":
        nodeids.insert(0, "test_case.py::test_first")
    if setting in {"shared_parameter", "param_index"}:
        cases = ("first", "second") if setting == "shared_parameter" else ("0", "1")
        nodeids = [f"test_case.py::test_case[{case}]" for case in cases]
    assert json.loads((tmp_path / manifest).read_bytes())["nodeids"] == nodeids
    command = [*cmd, "--junitxml", junit]
    assert summary_main([*direct, "--collect-nodeids", "--collection-manifest", manifest, "--junit-xml-path", junit, *command]) == 0
    assert summary_main([*agg, "--aggregate-from", "tmp/run.json", *command]) == 0
    for enabled, expected in [("yes", 0), ("no", 1)]:
        monkeypatch.setenv("CASE_ENABLED", enabled)
        assert summary_main([*direct, "--collect-nodeids", "--collection-manifest", manifest, "--reuse-only", *command]) == expected
        assert summary_main([*agg, "--aggregate", "--reuse-only", *command]) == expected
    assert summary_main([*direct, *command]) == 1
    outcome = "errors" if setting == "usefixtures" else "failed"
    counts = json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]
    assert counts[outcome] == (2 if setting == "param_index" else 1)
    if setting in {"fixture_scope", "shared_parameter"}:
        assert counts["passed"] == 1


@pytest.mark.parametrize("binding", ["fixture", "hook", "dynamic-fixture", "worker-dynamic-fixture"])
def test_unverifiable_binding_requires_fresh_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, binding: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("SERVICE_ENABLED", "yes")
    if "dynamic" in binding:
        plugin = (
            "def make_fixture(value):\n    @pytest.fixture\n    def available(): return value\n    return available\n"
            "available = make_fixture(os.environ['SERVICE_ENABLED'] == 'yes')\n"
        )
        test = "def test_service(request): assert request.getfixturevalue('available')\n"
    else:
        method = ("    def pytest_runtest_setup(self): assert self.enabled\n" if binding == "hook" else
                  "    @pytest.fixture\n    def available(self): return self.enabled\n")
        plugin = ("class Service:\n    def __init__(self, enabled): self.enabled = enabled\n" + method +
                  "def pytest_configure(config): config.pluginmanager.register(Service(os.environ['SERVICE_ENABLED'] == 'yes'))\n"
                  "pytest_configure.llmwiki_probe_safe = True\n")
        test = "def test_service(): pass\n" if binding == "hook" else "def test_service(available): assert available\n"
    (tmp_path / "conftest.py").write_text("import os, pytest\n" + plugin)
    (tmp_path / "test_service.py").write_text(test)
    common = ["--vault", str(tmp_path), "--suite", "full"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if binding.startswith("worker"):
        cmd.extend(["-p", "xdist.plugin", "-n1"])
    manifest = "tmp/manifest.json"
    collected = summary_main([*common, "--collection-only", "--collect-nodeids", "--out", manifest, *cmd])
    assert collected == (0 if "dynamic" in binding else 1)
    run = [*common, "--out", "tmp/run.json", "--junit-xml-path", "tmp/results.xml"]
    if collected == 0:
        run.extend(["--collection-manifest", manifest])
    cmd.extend(["--junitxml", "tmp/results.xml"])
    assert summary_main([*run, *cmd]) == 0
    passing = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert passing["counts"]["passed"] == 1
    assert not passing["represents_full_suite"]
    assert passing["toolchain_fingerprint"] == "unavailable"
    monkeypatch.setenv("SERVICE_ENABLED", "no")
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    aggregate = [*common, "--out", "tmp/agg.json", "--aggregate-from", "tmp/run.json"]
    assert summary_main([*aggregate, *cmd]) == 1
    assert summary_main([*aggregate, "--reuse-only", *cmd]) == 1
    assert summary_main([*common, "--out", "tmp/fresh.json", *cmd]) == 1
    assert json.loads((tmp_path / "tmp/fresh.json").read_bytes())["counts"]["errors" if binding == "hook" else "failed"] == 1


@pytest.mark.parametrize("distributed", [False, True], ids=["opaque-object", "worker-specific-value"])
def test_unverifiable_parameter_allows_fresh_execution_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    parameter = "os.environ['PYTEST_XDIST_WORKER']" if distributed else "object()"
    (tmp_path / "test_case.py").write_text(
        f"import os, pytest\n@pytest.mark.parametrize('value', [{parameter}], ids=['case'])\ndef test_case(value): pass\n"
    )
    args = ["--vault", str(tmp_path), "--out", "tmp/report.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        cmd.extend(["-p", "xdist.plugin", "-n2"])
    assert summary_main([*args, *cmd]) == 0
    report = json.loads((tmp_path / "tmp/report.json").read_bytes())
    assert report["counts"]["passed"] == 1
    assert report["toolchain_fingerprint"] == "unavailable"
    assert summary_main([*args, "--reuse-only", *cmd]) == 1


def test_duplicate_nodeids_require_fresh_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("FIRST_VALUE", "pass")
    (tmp_path / "test_sample.py").write_text(
        "import os\nvalues = iter([os.environ['FIRST_VALUE'], 'pass'])\n"
        "def pytest_generate_tests(metafunc): metafunc.parametrize('value', [next(values)], ids=['case'])\npytest_generate_tests.llmwiki_probe_safe = True\n"
        "def test_case(value): assert value == 'pass'\n"
    )
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest", "--keep-duplicates", "test_sample.py", "test_sample.py"]
    assert summary_main([*run, *cmd]) == 0
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["passed"] == 2
    monkeypatch.setenv("FIRST_VALUE", "fail")
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert summary_main([*run, *cmd]) == 1
    counts = json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]
    assert (counts["failed"], counts["passed"]) == (1, 1)


def test_socket_worker_runs_without_controller_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import execnet
    from execnet.script import socketserver

    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    checkout = tmp_path / "worker"
    checkout.mkdir()
    (checkout / "test_case.py").write_text("def test_case(): pass\n")
    group = execnet.Group()
    try:
        gateway = group.makegateway(f"popen//python={sys.executable}")
        server = gateway.remote_exec(socketserver)
        server.send(("127.0.0.1", 0))
        host, port = server.receive(timeout=15)
        monkeypatch.setenv("PYTEST_ADDOPTS", f"--dist=load --max-worker-restart=0 --tx=socket={host}:{port}//chdir={checkout}")
        command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin"]
        args = ["--vault", str(tmp_path), "--out", "tmp/report.json", "--timeout-seconds", "30"]
        assert summary_main([*args, *command]) == 0
        report = json.loads((tmp_path / "tmp/report.json").read_bytes())
        assert report["counts"]["passed"] == 1
        assert report["toolchain_fingerprint"] == "unavailable"
        assert summary_main([*args, "--reuse-only", *command]) == 1
    finally:
        group.terminate(timeout=10)


@pytest.mark.parametrize("distributed", [False, True], ids=["serial", "xdist"])
@pytest.mark.parametrize("finalizer", [
    "def pytest_sessionfinish(session): record(session.config)",
    "def pytest_unconfigure(config): record(config)",
    "@pytest.hookimpl(wrapper=True)\ndef pytest_runtestloop(session):\n"
    "    result = yield\n    record(session.config)\n    return result",
], ids=["sessionfinish", "unconfigure", "runtestloop"])
def test_probe_preserves_finalizer_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool,
                                         finalizer: str) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_sample.py").write_text("def test_sample(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "import pytest\nfrom pathlib import Path\noutcomes = []\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call': outcomes.append(report.outcome)\n"
        "def record(config):\n"
        "    process = getattr(config, 'workerinput', {}).get('workerid', 'controller')\n"
        "    Path('tmp', process).write_text(' '.join(outcomes))\n"
        f"{finalizer}\n"
    )
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        command += ["-p", "xdist.plugin", "-n", "1"]
    for flags in ([], ["--reuse-only"]):
        assert summary_main([*args, *flags, *command]) == 0
        for process in (["controller", "gw0"] if distributed else ["controller"]):
            assert (tmp_path / "tmp" / process).read_text() == "passed"


def test_unverified_cmdline_wrapper_only_runs_for_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "tmp").mkdir(exist_ok=True)
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "import pytest\nfrom pathlib import Path\noutcomes = []\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call': outcomes.append(report.outcome)\n"
        "@pytest.hookimpl(wrapper=True)\ndef pytest_cmdline_main():\n"
        "    result = yield\n    Path('tmp/result').write_text(' '.join(outcomes))\n    return result\n"
    )
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*run, *cmd]) == 0
    assert (tmp_path / "tmp/result").read_text() == "passed"
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert (tmp_path / "tmp/result").read_text() == "passed"


@pytest.mark.parametrize(("hook", "distributed"), [
    (hook, distributed)
    for hook in ("pytest_collection", "pytest_collection_finish", "pytest_collection_modifyitems",
                 "pytest_collectstart", "pytest_itemcollected", "pytest_collectreport", "pytest_deselected",
                 "pytest_collect_file", "pytest_make_collect_report")
    for distributed in (False, True)
] + [("pytest_report_collectionfinish", False)])  # The terminal reporter runs this hook in serial collection.
def test_unverified_collection_hook_preserves_execution_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool, hook: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    result = tmp_path / "tmp/result"
    result.parent.mkdir(exist_ok=True)
    result.write_text("previous run")
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    argument = "session" if hook == "pytest_collection_modifyitems" else ""
    guard = "if not session.config.option.collectonly: " if argument else ""
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\nresult = Path('tmp/result')\n"
        f"def {hook}({argument}):\n    {guard}result.write_text('pending')\n"
        "def pytest_runtest_logreport(report):\n    if report.when == 'call': result.write_text(report.outcome)\n"
    )
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        cmd.extend(["-p", "xdist.plugin", "-n1"])
    if hook == "pytest_deselected":
        (tmp_path / "test_other.py").write_text("def test_other(): pass\n")
        cmd.extend(["-k", "test_ok"])
    assert summary_main([*run, "--collection-only", "--collect-nodeids", *cmd]) == 1
    assert result.read_text() == "previous run"
    assert summary_main([*run, *cmd]) == 0
    assert result.read_text() == "passed"
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert result.read_text() == "passed"


@pytest.mark.parametrize("source", ["conftest", "console-plugin", "worker-plugin"])
def test_import_writer_preserves_completed_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    result = tmp_path / "tmp/result"
    result.parent.mkdir(exist_ok=True)
    result.write_bytes(b"previous run")
    plugin = "conftest" if source == "conftest" else "writer"
    (tmp_path / f"{plugin}.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "log = Path('tmp/result').open('w') if os.getenv('RECORD_RESULT') else None\n"
        "def pytest_runtest_logreport(report):\n"
        "    if log and report.when == 'call':\n        log.write(report.outcome)\n        log.flush()\n"
    )
    (tmp_path / "test_ok.py").write_text("def test_ok(): pass\n")
    command = ["--", sys.executable, "-m", "pytest"]
    if source == "console-plugin":
        command = ["--", "pytest"]
        monkeypatch.setenv("PYTEST_ADDOPTS", "-p writer")
    elif source == "worker-plugin":
        command.extend(["-p", "xdist.plugin", "--dist=load", "--max-worker-restart=0",
                        "--tx=popen//env:PYTEST_ADDOPTS=-p writer"])
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    if source == "conftest":
        # Start with reusable evidence, then enable recording with unchanged source.
        monkeypatch.delenv("RECORD_RESULT", raising=False)
        assert summary_main([*run, *command]) == 0
        assert summary_main([*run, "--reuse-only", *command]) == 0
        monkeypatch.setenv("RECORD_RESULT", "1")
        assert summary_main([*run, "--reuse-only", *command]) == 1
        assert result.read_bytes() == b"previous run"
    monkeypatch.setenv("RECORD_RESULT", "1")
    assert summary_main([*run, "--collection-only", "--collect-nodeids", *command]) == 1
    assert result.read_bytes() == b"previous run"
    assert summary_main([*run, *command]) == 0
    assert result.read_bytes() == b"passed"
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["counts"]["passed"] == 1 and report["toolchain_fingerprint"] == "unavailable"
    assert summary_main([*run, "--reuse-only", *command]) == 1
    assert result.read_bytes() == b"passed"


@pytest.mark.parametrize("effect", ["process", "directory", "network"])
def test_import_side_effect_requires_fresh_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effect: str,
) -> None:
    import socket

    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("IMPORT_EFFECT", raising=False)
    result = tmp_path / "tmp/result"
    result.parent.mkdir(exist_ok=True)
    result.write_text("previous run")
    directory = tmp_path / "tmp/import-created"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as receiver:
        receiver.bind(("127.0.0.1", 0))
        receiver.setblocking(False)
        operations = {
            "process": "    subprocess.run([sys.executable, '-c', "
                       "\"from pathlib import Path; Path('tmp/result').write_text('executed')\"], check=True)\n",
            "directory": "    Path('tmp/import-created').mkdir()\n",
            "network": "    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:\n"
                       f"        sender.sendto(b'executed', {receiver.getsockname()!r})\n",
        }
        (tmp_path / "test_sample.py").write_text(
            "import os, socket, subprocess, sys\nfrom pathlib import Path\n"
            "if os.getenv('IMPORT_EFFECT'):\n" + operations[effect] + "def test_ok(): pass\n"
        )
        run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
        command = ["--", sys.executable, "-m", "pytest"]
        assert summary_main([*run, *command]) == 0
        assert summary_main([*run, "--reuse-only", *command]) == 0
        monkeypatch.setenv("IMPORT_EFFECT", "1")

        for flags in (["--reuse-only"], ["--collection-only", "--collect-nodeids"]):
            assert summary_main([*run, *flags, *command]) == 1
            assert result.read_text() == "previous run"
            assert not directory.exists()
            with pytest.raises(BlockingIOError):
                receiver.recvfrom(64)

        assert summary_main([*run, *command]) == 0
        report = json.loads((tmp_path / "tmp/run.json").read_bytes())
        assert report["counts"]["passed"] == 1
        assert report["toolchain_fingerprint"] == "unavailable"
        assert summary_main([*run, "--reuse-only", *command]) == 1
        if effect == "process":
            assert result.read_text() == "executed"
        elif effect == "directory":
            assert directory.is_dir()
        else:
            assert receiver.recvfrom(64)[0] == b"executed"
            with pytest.raises(BlockingIOError):
                receiver.recvfrom(64)


@pytest.mark.parametrize("source", ["cli", "environment", "ini", "console-ini", "console-environment", "worker-environment"])
def test_initial_plugin_hook_keeps_completed_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    start = (
        "@pytest.hookimpl(wrapper=True)\ndef pytest_load_initial_conftests():\n"
        "    result.write_text('started')\n    return (yield)\n"
        if source == "cli" else "def pytest_addhooks(): result.write_text('started')\n"
    )
    (tmp_path / "writer.py").write_text(
        "from pathlib import Path\nimport pytest\nresult = Path('tmp/result')\n"
        + start + "def pytest_sessionfinish(): result.write_text('finished')\n"
    )
    (tmp_path / "tmp").mkdir(exist_ok=True)
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    command = ["--", "pytest"] if source.startswith("console-") else ["--", sys.executable, "-m", "pytest"]
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    if source == "cli":
        command.extend(["-p", "writer"])
    elif source == "worker-environment":
        command.extend(["-p", "xdist.plugin", "--dist=load", "--max-worker-restart=0", "--tx=popen//env:PYTEST_ADDOPTS=-p writer"])
    elif source.endswith("environment"):
        monkeypatch.setenv("PYTEST_ADDOPTS", "-p writer")
    else:
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -p writer\n")
    result = tmp_path / "tmp/result"
    result.write_text("previous")
    assert summary_main([*run, "--collection-only", "--collect-nodeids", *command]) == 1
    assert result.read_text() == "previous"
    assert summary_main([*run, *command]) == 0
    assert (tmp_path / "tmp/result").read_text() == "finished"
    assert summary_main([*run, "--reuse-only", *command]) == 1
    assert (tmp_path / "tmp/result").read_text() == "finished"


def test_skipif_change_invalidates_execution_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    tools_dir = tmp_path / "tmp/bin"
    tools_dir.mkdir(parents=True)
    tool = tools_dir / "optional-test-tool.cmd"
    monkeypatch.setenv("PATH", str(tools_dir) + os.pathsep + os.environ["PATH"])
    (tmp_path / "test_example.py").write_text(
        "import shutil, pytest\ndef test_ok(): pass\n"
        "@pytest.mark.skipif(shutil.which('optional-test-tool.cmd') is None, reason='optional dependency')\n"
        "def test_optional(): assert False\n"
    )
    common = ["--vault", str(tmp_path), "--suite", "unit"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n1"]
    run = [*common, "--out", "tmp/run.json"]
    aggregate = [*common, "--out", "tmp/aggregate.json"]
    assert summary_main([*run, *command]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
    for expected in (0, 1):
        if expected:
            tool.touch()
            tool.chmod(0o755)
        assert summary_main([*run, "--reuse-only", *command]) == expected
        assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == expected
    assert summary_main([*run, *command]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize(("decoration", "owner", "outcome"), [
    ("unittest.skipUnless(enabled, 'optional')", "TestOptional.test_optional", "skipped"),
    ("(unittest.expectedFailure if not enabled else lambda obj: obj)", "TestOptional.test_optional", "xfailed"),
    ("(unittest.expectedFailure if not enabled else lambda obj: obj)", "TestOptional", "xfailed"),
    ("pytest.mark.xfail(not enabled, run=False, reason='optional')", "TestOptional.test_optional", "xfailed"),
    ("pytest.mark.xfail(not enabled, raises=AssertionError, reason='optional')", "TestOptional.test_optional", "xfailed"),
], ids=["unittest-skip", "expected-failure-method", "expected-failure-class", "xfail-not-run", "xfail-raises"])
def test_conditional_outcome_change_requires_fresh_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decoration: str, owner: str, outcome: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("OPTIONAL_TEST", raising=False)
    (tmp_path / "test_optional.py").write_text(
        "import os, pytest, unittest\nenabled = bool(os.getenv('OPTIONAL_TEST'))\ndef test_ok(): pass\n"
        "class TestOptional(unittest.TestCase):\n    def test_optional(self): assert False\n"
        f"{owner} = {decoration}({owner})\n"
    )
    run = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*run, *cmd]) == 0
    counts = json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]
    assert counts["passed"] == counts[outcome] == 1
    assert summary_main([*run, "--reuse-only", *cmd]) == 0
    monkeypatch.setenv("OPTIONAL_TEST", "1")
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert summary_main([*run, "--reuse-if-current", *cmd]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


def test_aggregate_rechecks_collected_symlink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    green, red = tmp_path / "green.py", tmp_path / "red.py"
    green.write_text("def test_value(): pass\n")
    red.write_text("def test_value(): assert False\n")
    link = tmp_path / "test_link.py"
    _symlink(link, green)
    common = ["--vault", str(tmp_path), "--suite", "full"]
    run = [*common, "--out", "tmp/run.json"]
    aggregate = [*common, "--aggregate-from", "tmp/run.json", "--out", "tmp/aggregate.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*run, *cmd]) == 0
    assert summary_main(aggregate) == 0
    link.unlink()
    _symlink(link, red)
    assert summary_main(aggregate) == 1
    report = json.loads((tmp_path / "tmp/aggregate.json").read_bytes())
    assert report["status"] == "fail" and not report["represents_full_suite"]
    assert summary_main([*run, *cmd]) == 1


def test_cache_directory_cycle_preserves_execution_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    cache = tmp_path / ".pytest_cache/d/plugin"
    cache.mkdir(parents=True)
    _symlink(cache / "alias", cache.parent, directory=True)
    (tmp_path / "conftest.py").write_text(
        "def pytest_generate_tests(metafunc):\n"
        "    directory = metafunc.config.cache.mkdir('plugin')\n"
        "    assert (directory / 'alias' / 'plugin').samefile(directory)\npytest_generate_tests.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_ok.py").write_text("def test_ok(): pass\n")
    run = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*run, *cmd]) == 0
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["passed"] == 1
    assert summary_main([*run, "--reuse-only", *cmd]) == 0
    assert (cache / "alias").resolve() == cache.parent


def test_configured_result_files_belong_to_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "conftest.py").write_text(
        "import pytest\n@pytest.hookimpl(tryfirst=True)\n"
        "def pytest_configure(config):\n"
        "    config.option.xmlpath = 'tmp/results.xml'\n"
        "    config.option.junitprefix = 'project'\n"
        "    config.option.log_file = 'tmp/test.log'\n"
        "pytest_configure.llmwiki_probe_safe = True\n"
        "def pytest_sessionstart(session):\n"
        "    session.config.option.junitprefix = 'after-writer-construction'\n"
        "    session.config.pluginmanager.get_plugin('logging-plugin').set_log_path('tmp/test.log')\n"
        "pytest_sessionstart.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_sample.py").write_text("import logging\ndef test_ok(): logging.warning('execution evidence')\n")
    args = ["--vault", str(tmp_path), "--collect-nodeids"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    xml = tmp_path / "tmp/results.xml"
    subprocess.run(cmd[1:], cwd=tmp_path, check=True, capture_output=True, timeout=30)
    log = tmp_path / "tmp/test.log"
    original_log = log.read_bytes()
    assert b"execution evidence" in original_log
    original = xml.read_bytes()
    assert summary_main([*args, "--collection-only", "--out", "tmp/manifest.json", *cmd]) == 0
    assert xml.read_bytes() == original
    assert log.read_bytes() == original_log
    run = [*args, "--collection-manifest", "tmp/manifest.json", "--out", "tmp/run.json", "--junit-xml-path", "tmp/results.xml"]
    assert summary_main([*run, *cmd]) == 0
    assert [case.get("name") for case in ET.parse(xml).iter("testcase")] == ["test_ok"]
    assert next(ET.parse(xml).iter("testcase")).get("classname") == "project.test_sample"
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", "tmp/run.json",
                         "--full-collection-manifest", "tmp/manifest.json", "--junit-xml-path", str(xml)]) == 0
    completed = xml.read_bytes()
    completed_log = log.read_bytes()
    assert b"execution evidence" in completed_log
    assert summary_main([*run, "--reuse-only", *cmd]) == 0
    assert xml.read_bytes() == completed
    assert log.read_bytes() == completed_log


@pytest.mark.parametrize("workers", [0, 2], ids=["serial", "xdist"])
@pytest.mark.parametrize("collect", [False, True], ids=["direct", "with-manifest"])
def test_execution_plugin_preserves_result_and_disables_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int, collect: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_case.py").write_text(
        "import pytest\nfrom pathlib import Path\n"
        "class Reporter:\n"
        "    def pytest_runtest_logreport(self, report):\n"
        "        if report.when == 'call': Path('tmp/outcome').write_text(report.outcome)\n"
        "@pytest.fixture(scope='session')\ndef reporter(pytestconfig):\n"
        "    plugin = Reporter()\n    pytestconfig.pluginmanager.register(plugin)\n"
        "    pytestconfig.add_cleanup(lambda: pytestconfig.pluginmanager.unregister(plugin))\n"
        "def test_case(reporter): pass\n"
    )
    (tmp_path / "tmp").mkdir(exist_ok=True)
    args = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/run.json"]
    if collect:
        args.append("--collect-nodeids")
    cmd = ["--", sys.executable, "-m", "pytest"]
    if workers:
        cmd += ["-p", "xdist.plugin", "-n", str(workers)]
    assert summary_main([*args, *cmd]) == 0
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert (tmp_path / "tmp/outcome").read_text() == "passed"
    assert report["returncode"] == 0 and report["counts"]["passed"] == 1
    assert report["toolchain_fingerprint"] == "unavailable" and not report["represents_full_suite"]
    assert summary_main([*args, "--reuse-only", *cmd]) == 1


@pytest.mark.parametrize("process", ["serial", "xdist-worker", "xdist-controller"])
def test_removing_startup_plugin_invalidates_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    controller_only = process == "xdist-controller"
    hook = ("def pytest_sessionfinish(session):\n    if not hasattr(session.config, 'workerinput'): session.exitstatus = 1"
            if controller_only else "def pytest_runtest_setup(item): raise RuntimeError('setup failed')")
    (tmp_path / "checks.py").write_text(hook + "\n")
    condition = " and not hasattr(config, 'workerinput')" if controller_only else ""
    (tmp_path / "conftest.py").write_text(
        "import os\ndef pytest_configure(config):\n"
        f"    if os.environ['CHECKS'] == 'off'{condition}: config.pluginmanager.unregister(name='checks')\n"
        "pytest_configure.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    cmd = ["--", sys.executable, "-m", "pytest", "-p", "checks", "--junitxml=tmp/results.xml"]
    if process != "serial":
        cmd += ["-p", "xdist.plugin", "-n1"]
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/run.json", "--junit-xml-path", "tmp/results.xml"]
    monkeypatch.setenv("CHECKS", "off")
    assert summary_main([*args, *cmd]) == 0
    assert summary_main([*args, "--reuse-only", *cmd]) == 0
    monkeypatch.setenv("CHECKS", "on")
    assert summary_main([*args, "--reuse-only", *cmd]) == 1
    assert summary_main([*args, "--reuse-if-current", *cmd]) == 1
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["status"] == "fail"
    assert report["counts"]["passed" if controller_only else "errors"] == 1


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX interpreter wrapper")
@pytest.mark.parametrize("worker", [False, True], ids=["console", "xdist-worker"])
def test_execution_only_launcher_drift_cannot_publish_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker: bool) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTHONOPTIMIZE", raising=False)
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    (tmp_path / "test_flags.py").write_text(
        "import sys, pytest\nfrom pathlib import Path\ndef test_flags():\n"
        "    Path('tmp/opt').write_text(str(sys.flags.optimize))\n"
        "    if not sys.flags.optimize: pytest.fail('requires optimization')\n"
    )
    wrapper = tmp_path / "tmp" / ("worker-python" if worker else "pytest")
    wrapper.parent.mkdir(exist_ok=True)
    entry = "" if worker else "-m pytest"
    wrapper.write_text(
        '#!/bin/sh\necho launch >>tmp/launches\nif [ "$(wc -l <tmp/launches)" -eq 2 ]; then opt=-O; fi\n'
        f'exec "$TEST_PYTHON" $opt {entry} "$@"\n'
    )
    wrapper.chmod(0o755)
    cmd = ([sys.executable, "-m", "pytest", "-p", "xdist.plugin", "--dist=load", "--tx=popen//python=tmp/worker-python"]
           if worker else [str(wrapper)])
    args = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    with pytest.raises(ValueError, match="actual pytest launcher"):
        summary_main([*args, "--", *cmd])
    assert (tmp_path / "tmp/opt").read_text() == "1"
    assert not (tmp_path / "tmp/run.json").exists()
    assert summary_main([*args, "--reuse-only", "--", *cmd]) == 1
    assert subprocess.run(cmd, cwd=tmp_path, capture_output=True, timeout=30).returncode == 1
    assert (tmp_path / "tmp/opt").read_text() == "0"


def test_only_execution_submits_pastebin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\nfrom _pytest import pastebin\n"
        "def record(contents):\n"
        "    with Path('tmp/pastes').open('a') as out: print('paste', file=out)\n"
        "    return 'local'\n"
        "pastebin.create_new_paste = record\n"
        "def pytest_configure(config): config.option.pastebin = 'all'\n"
        "pytest_configure.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    (tmp_path / "tmp").mkdir(exist_ok=True)
    args = ["--vault", str(tmp_path), "--out", "tmp/report.json", "--collect-nodeids"]
    cmd = ["--", sys.executable, "-m", "pytest", "--pastebin=all"]
    for flags in ([], ["--reuse-only"]):
        assert summary_main([*args, *flags, *cmd]) == 0
        assert (tmp_path / "tmp/pastes").read_text().splitlines() == ["paste"]


def test_aggregation_can_reopen_collected_unicode_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    target = tmp_path / "test_cafe\u0301.py"
    target.write_text("def test_ok(): pass\n")
    args = ["--vault", str(tmp_path), "--suite", "unit"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, "--out", "tmp/run.json", *cmd]) == 0
    assert summary_main([*args, "--aggregate-from", "tmp/run.json", "--out", "tmp/aggregate.json", *cmd]) == 0
    recorded = json.loads((tmp_path / "tmp/aggregate.json").read_bytes())["test_target_fingerprints"]
    assert recorded == [{"path": target.name, "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}]


@pytest.mark.parametrize("cleanup", ["def pytest_sessionfinish(session): lock(session.config).unlink()",
                                     "def pytest_unconfigure(config): lock(config).unlink()"])
@pytest.mark.parametrize("workers", [0, 1])
def test_probe_leaves_paired_session_lifecycle_to_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int, cleanup: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def lock(config):\n"
        "    return Path(getattr(config, 'workerinput', {}).get('workerid', 'controller') + '.lock')\n"
        "def pytest_sessionstart(session): lock(session.config).touch(exist_ok=False)\n"
        f"{cleanup}\n"
    )
    args = ["--vault", str(tmp_path), "--out", "tmp/report.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if workers:
        cmd.extend(["-p", "xdist.plugin", "-n", str(workers)])
    assert summary_main([*args, *cmd]) == 0
    assert not list(tmp_path.glob("*.lock"))
    assert json.loads((tmp_path / "tmp/report.json").read_bytes())["toolchain_fingerprint"] == "unavailable"
    assert summary_main([*args, "--reuse-only", *cmd]) == 1
    assert summary_main(["--vault", str(tmp_path), "--collect-nodeids", "--collection-only",
                         "--out", "tmp/manifest.json", *cmd]) == 1
    assert not (tmp_path / "tmp/manifest.json").exists()
    assert not list(tmp_path.glob("*.lock"))
    assert subprocess.run(cmd[1:], cwd=tmp_path, capture_output=True, timeout=30).returncode == 0


@pytest.mark.parametrize("workers", [0, 1], ids=["serial", "xdist"])
def test_unpaired_sessionstart_preserves_execution_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def pytest_sessionstart(session):\n"
        "    global output\n"
        "    output = Path(getattr(session.config, 'workerinput', {}).get('workerid', 'controller') + '.result')\n"
        "    output.write_text('')\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call': output.write_text(report.outcome)\n"
    )
    (tmp_path / "test_ok.py").write_text("def test_ok(): pass\n")
    args = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if workers:
        cmd += ["-p", "xdist.plugin", "-n1"]
    assert summary_main([*args, *cmd]) == 0
    results = [tmp_path / "controller.result"]
    if workers:
        results.append(tmp_path / "gw0.result")
    assert all(path.read_text() == "passed" for path in results)
    assert summary_main([*args, "--reuse-only", *cmd]) == 1
    assert summary_main(["--vault", str(tmp_path), "--collect-nodeids", "--collection-only",
                         "--out", "tmp/manifest.json", *cmd]) == 1
    assert not (tmp_path / "tmp/manifest.json").exists()
    assert all(path.read_text() == "passed" for path in results)


@pytest.mark.parametrize("distributed", [False, True])
def test_configure_output_and_lock_belong_to_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_example.py").write_text("def test_ok(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def pytest_configure(config):\n"
        "    global result, lock\n"
        "    name = getattr(config, 'workerinput', {}).get('workerid', 'controller')\n"
        "    result, lock = Path(name + '.result'), Path(name + '.lock')\n"
        "    result.write_text('')\n"
        "    lock.touch(exist_ok=False)\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.when == 'call': result.write_text(report.outcome)\n"
        "def pytest_sessionfinish(session): lock.unlink()\n"
    )
    args = ["--vault", str(tmp_path), "--out", "tmp/report.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        cmd += ["-p", "xdist.plugin", "-n1"]
    for _ in range(2):
        assert summary_main([*args, *cmd]) == 0
        assert summary_main([*args, "--reuse-only", *cmd]) == 1
        assert summary_main([*args, "--out", "tmp/manifest.json", "--collection-only", "--collect-nodeids", *cmd]) == 1
        assert not (tmp_path / "tmp/manifest.json").exists()
        assert not list(tmp_path.glob("*.lock"))
        for name in (["controller", "gw0"] if distributed else ["controller"]):
            assert (tmp_path / f"{name}.result").read_text() == "passed"


@pytest.mark.parametrize("workers", [0, 1], ids=["serial", "xdist"])
@pytest.mark.parametrize(("configure", "filename", "body", "outcome"), [
    ("config.addinivalue_line('filterwarnings', policy)", "test_example.py",
     "import warnings\ndef test_warning(): warnings.warn('message')\n", "failed"),
    ("config.option.runxfail = policy == 'error'", "test_example.py",
     "import pytest\n@pytest.mark.xfail\ndef test_xfail(): assert False\ndef test_ok(): pass\n", "failed"),
    ("if policy == 'error': config.addinivalue_line('usefixtures', 'resource')", "test_example.py",
     "import pytest\n@pytest.fixture\ndef resource(): raise ValueError('unavailable')\ndef test_ok(): pass\n", "errors"),
    ("config.getini('doctest_optionflags')[:] = ['ELLIPSIS'] if policy == 'ignore' else []", "test_example.txt",
     '>>> print("abcdef")\nabc...\n', "failed"),
    ("", "test_policy.py", "def test_policy(pytestconfig): assert pytestconfig.getoption('--policy') == 'ignore'\n", "failed"),
], ids=["warnings", "runxfail", "usefixtures", "doctest", "parsed-default"])
def test_configured_outcome_policy_controls_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int, configure: str, filename: str, body: str, outcome: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    hook = (
        "def pytest_configure(config):\n"
        f"    policy = os.environ['TEST_POLICY']\n    {configure}\n"
        "pytest_configure.llmwiki_probe_safe = True\n" if configure else
        "def pytest_addoption(parser): parser.addoption('--policy', default=os.environ['TEST_POLICY'])\npytest_addoption.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "conftest.py").write_text("import os\n" + hook)
    (tmp_path / filename).write_text(body)
    cmd = ["--", sys.executable, "-m", "pytest"]
    if workers:
        cmd.extend(["-p", "xdist.plugin", "-n1"])
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    direct = [*args, "--out", "tmp/direct.json"]
    aggregate = [*args, "--out", "tmp/aggregate.json"]
    monkeypatch.setenv("TEST_POLICY", "ignore")
    assert summary_main([*direct, *cmd]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/direct.json", *cmd]) == 0
    for setting, expected_status in [("ignore", 0), ("error", 1)]:
        monkeypatch.setenv("TEST_POLICY", setting)
        assert summary_main([*direct, "--reuse-only", *cmd]) == expected_status
        assert summary_main([*aggregate, "--aggregate", "--reuse-only", *cmd]) == expected_status
    assert summary_main([*direct, "--reuse-if-current", *cmd]) == 1
    assert json.loads((tmp_path / "tmp/direct.json").read_bytes())["counts"][outcome] == 1


@pytest.mark.parametrize(("filename", "source"), [
    ("conftest.py", "def pytest_addoption(parser): parser.addini('opaque', 'plugin sentinel', default=object())\n"
     "pytest_addoption.llmwiki_probe_safe = True\n"),
    ("conftest.py", 'exec("def pytest_runtest_setup(): pass")\n'),
    ("conftest.py", "def decorate(func):\n"
     "    def setup(): func()\n"
     "    return setup\n"
     "@decorate\ndef pytest_runtest_setup(): pass\n"),
    ("test_example.py", 'exec("def test_generated(): pass")\n'),
    ("test_example.py", "class Contract:\n    def check(self=None): assert self is not None\ntest_ok = Contract().check\n"),
], ids=["opaque-setting", "hook-without-source-file", "hook-with-opaque-capture", "test-without-source-file", "bound-test"])
def test_unverifiable_callable_or_setting_allows_fresh_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, source: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_example.py").write_text("def test_ok(): pass\n")
    (tmp_path / filename).write_text(source)
    args = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/direct.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, *cmd]) == 0
    report = json.loads((tmp_path / "tmp/direct.json").read_bytes())
    assert report["counts"]["passed"] == 1
    assert report["toolchain_fingerprint"] == "unavailable"
    assert not report["represents_full_suite"]
    assert summary_main([*args, "--reuse-only", *cmd]) == 1


@pytest.mark.parametrize("workers", [0, 1], ids=["serial", "xdist"])
@pytest.mark.parametrize("hook", [
    "cmdline_main", "configure", "ignore_collect", "collect_ignore", "collect_ignore_glob", "deselected", "silent_remove",
    pytest.param("imported", marks=pytest.mark.skipif(pytest.version_tuple < (8, 4), reason="requires collect_imported_tests")),
])
def test_configured_targets_cannot_certify_full_suite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int, hook: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_green.py").write_text("def test_green(): pass\n")
    (tmp_path / "test_red.py").write_text("def test_red(): assert False\n")
    if hook == "imported":
        (tmp_path / "test_red.py").rename(tmp_path / "helpers.py")
        (tmp_path / "test_green.py").write_text("from helpers import test_red\ndef test_green(): pass\n")
    monkeypatch.setenv("QUICK_TESTS", "1")
    hooks = {
        "imported": "import os\ndef pytest_configure(config):\n"
                    "    if os.getenv('QUICK_TESTS'): config._inicache['collect_imported_tests'] = False\n"
                    "pytest_configure.llmwiki_probe_safe = True\n",
        "collect_ignore": "import os\ncollect_ignore = ['test_red.py'] if os.getenv('QUICK_TESTS') else ['absent.py']\n",
        "collect_ignore_glob": "import os\ncollect_ignore_glob = ['*_red.py'] if os.getenv('QUICK_TESTS') else ['*_absent.py']\n",
        "cmdline_main": "import os, pytest\n@pytest.hookimpl(tryfirst=True)\ndef pytest_cmdline_main(config):\n"
                        "    if os.getenv('QUICK_TESTS'): config.args[:] = ['test_green.py']\n"
                        "pytest_cmdline_main.llmwiki_probe_safe = True\n",
        "configure": "def pytest_configure(config): config.args[:] = ['test_green.py']\npytest_configure.llmwiki_probe_safe = True\n",
        "deselected": "import os\ndef pytest_collection_modifyitems(config, items):\n"
                      "    if os.getenv('QUICK_TESTS'): config.hook.pytest_deselected(items=[items.pop()])\npytest_collection_modifyitems.llmwiki_probe_safe = True\n",
        "silent_remove": "import os\ndef pytest_collection_modifyitems(items):\n"
                         "    if os.getenv('QUICK_TESTS'): items.pop()\npytest_collection_modifyitems.llmwiki_probe_safe = True\n",
        "ignore_collect": "import os\ndef pytest_ignore_collect(collection_path):\n"
                          "    if os.getenv('QUICK_TESTS') and collection_path.name == 'test_red.py': return True\npytest_ignore_collect.llmwiki_probe_safe = True\n",
    }
    (tmp_path / "conftest.py").write_text(hooks[hook])
    cmd = ["--", sys.executable, "-m", "pytest"]
    if workers:
        cmd.extend(["-p", "xdist.plugin", "-n1"])
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    ids, run, xml = "tmp/full-ids.json", "tmp/full.json", "tmp/full.xml"
    assert summary_main([*args, "--collection-only", "--out", ids, *cmd]) == 0
    assert json.loads((tmp_path / ids).read_bytes())["selection_kind"] == "selector_subset"
    assert summary_main([*args, "--collection-manifest", ids, "--out", run, "--junit-xml-path", xml,
                         *cmd, "--junitxml", xml]) == 0
    report = json.loads((tmp_path / run).read_bytes())
    assert report["counts"]["passed"] == 1
    assert not report["represents_full_suite"]
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", run,
                         "--full-collection-manifest", ids, "--junit-xml-path", xml]) == 1
    if hook != "configure":
        monkeypatch.delenv("QUICK_TESTS")
        assert summary_main([*args, "--collection-only", "--out", ids, *cmd]) == 0
        assert json.loads((tmp_path / ids).read_bytes())["selection_kind"] == "full_suite"
        assert subprocess.run(cmd[1:], cwd=tmp_path, capture_output=True, timeout=30).returncode == 1


def test_saved_manifest_rejects_reordered_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_order.py").write_text("def test_a(): pass\ndef test_b(): pass\n")
    (tmp_path / "conftest.py").write_text(
        "import os\ndef pytest_collection_modifyitems(items):\n    if os.getenv('REVERSE_ORDER'): items.reverse()\npytest_collection_modifyitems.llmwiki_probe_safe = True\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    manifest = "tmp/ids.json"
    assert summary_main([*args, "--out", manifest, "--collection-only", *cmd]) == 0
    monkeypatch.setenv("REVERSE_ORDER", "1")
    assert summary_main([*args, "--collection-manifest", manifest, "--out", "tmp/run.json", *cmd]) == 1
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["counts"]["passed"] == 2
    assert report["status"] == "fail" and not report["represents_full_suite"]
    assert "order differs" in report["nodeid_outcome_consistency"]["reason"]



@pytest.mark.parametrize("ordering", ["--failed-first", "plugin"])
def test_changed_collection_order_requires_fresh_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ordering: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_order.py").write_text(
        "seen = []\ndef test_a(): seen.append('a')\ndef test_b(): assert seen == ['a']\n"
    )
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    if ordering == "plugin":
        (tmp_path / "conftest.py").write_text(
            "def pytest_collection_modifyitems(config, items):\n"
            "    if config.cache.get('cache/lastfailed', {}): items.reverse()\npytest_collection_modifyitems.llmwiki_probe_safe = True\n"
        )
    else:
        command.append(ordering)
    assert summary_main([*args, *command]) == 0
    aggregate = ["--vault", str(tmp_path), "--out", "tmp/aggregate.json"]
    if ordering == "plugin":
        assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
        assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 0
    (tmp_path / ".pytest_cache/v/cache/lastfailed").write_text(json.dumps({"test_order.py::test_b": True}))
    assert summary_main([*args, "--reuse-only", *command]) == 1
    if ordering == "plugin":
        assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 1
    assert summary_main([*args, "--reuse-if-current", *command]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


def test_collection_keeps_configuration_and_ini_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "configured").mkdir()
    (tmp_path / "configured/test_one.py").write_text("def test_one():\n    pass\n", encoding="utf-8")
    (tmp_path / "pytest-alternate.ini").write_text("[pytest]\ntestpaths = configured\n", encoding="utf-8")
    digest = collect_pytest_nodeid_digest(
        tmp_path, [sys.executable, "-m", "pytest", "-cpytest-alternate.ini", "-o", "cache_dir=tmp/cache"],
        timeout_seconds=30,
    )
    assert digest["status"] == "collected"
    assert digest["sha256"] == hashlib.sha256(b"configured/test_one.py::test_one\n").hexdigest()


@pytest.mark.parametrize(("options", "ini", "env_options", "execution_verbosity", "selected_only"), [
    (["-oaddopts=-q"], "", "", "auto", False),
    (["-overbosity_test_cases=2"], "", "", "2", False),
    (["-o", "verbosity_test_cases=-2"], "", "", "-2", False),
    (["--override-ini=verbosity_test_cases=2", "--"], "", "", "2", False),
    (["--override-ini", "addopts=-q -k selected"], "", "", "auto", True),
    (["-o", "verbosity_test_cases=0", "-o", "verbosity_test_cases=2"], "", "", "2", False),
    ([], "verbosity_test_cases = 2\n", "", "2", False),
    ([], "", "-q -o verbosity_test_cases=2", "2", False),
], ids=["addopts", "attached", "separate", "long-equals", "addopts-selection", "repeated", "config", "environment"])
def test_collection_output_overrides_preserve_nodeids_and_execution_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], ini: str,
    env_options: str, execution_verbosity: str, selected_only: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTEST_ADDOPTS", env_options)
    (tmp_path / "pytest.ini").write_text(f"[pytest]\n{ini}", encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    # pytest 9.2 returns numeric verbosity ini values as integers; older versions
    # return strings. Verify the configured value without depending on that type.
    (tmp_path / "tests/test_sample.py").write_text(
        "def test_selected(request):\n"
        f"    assert str(request.config.getini('verbosity_test_cases')) == {execution_verbosity!r}\n"
        "def test_other():\n    pass\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", *options, "tests/test_sample.py"]
    assert summary_main([
        "--vault", str(tmp_path), "--suite", "unit", "--collect-nodeids",
        "--out", "tmp/summary.json", "--", *command,
    ]) == 0
    report = json.loads((tmp_path / "tmp/summary.json").read_text(encoding="utf-8"))
    nodeids = ["tests/test_sample.py::test_selected"]
    if not selected_only:
        nodeids.insert(0, "tests/test_sample.py::test_other")
    assert report["status"] == "pass"
    assert report["returncode"] == 0
    assert report["counts"]["passed"] == len(nodeids)
    assert report["pytest_collect_nodeid_digest"]["nodeid_count"] == len(nodeids)
    assert report["pytest_collect_nodeid_digest"]["sha256"] == hashlib.sha256(
        ("\n".join(nodeids) + "\n").encode(),
    ).hexdigest()
    assert report["nodeid_outcome_consistency"]["status"] == "pass"


@pytest.mark.parametrize(("options", "expected_count", "full_scope"), [
    (["--cache-clear", "--lf"], 2, False),
    (["--lf", "--last-failed-no-failures=all"], 1, False),
    (["--ff"], 2, True), (["--nf"], 2, True),
])
def test_collection_and_execution_share_cache_selection_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], expected_count: int, full_scope: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_pair.py").write_text("def test_one():\n    pass\ndef test_two():\n    pass\n", encoding="utf-8")
    cache = tmp_path / ".pytest_cache/v/cache/lastfailed"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"tests/test_pair.py::test_one": True}), encoding="utf-8")
    assert summary_main([
        "--vault", str(tmp_path), "--suite", "full", "--collect-nodeids", "--out", "tmp/cache-flags.json",
        "--", sys.executable, "-m", "pytest", *options, "-q",
    ]) == 0
    report = json.loads((tmp_path / "tmp/cache-flags.json").read_text(encoding="utf-8"))
    assert report["counts"]["passed"] == expected_count
    assert report["pytest_collect_nodeid_digest"]["nodeid_count"] == expected_count
    assert report["represents_full_suite"] is full_scope


def test_invalid_legacy_shards_cannot_cancel_count_drift_or_be_reused(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    command = ["python", "-m", "pytest"]
    paths = []
    for index, (passed, collected) in enumerate([(1, 2), (2, 1)]):
        report = build_report(
            tmp_path, command=command, suite="full", duration_ms=1, context=_fixed_context(),
            result=_result(returncode=0, stdout=f"{passed} passed"), collect_nodeids=True,
            collect_nodeid_digest={"status": "collected", "command": "python -m pytest --collect-only -q",
                                  "nodeid_count": collected, "sha256": str(index) * 64, "reason": ""},
        )
        # Older writers allowed a successful process to override failed evidence.
        report["status"] = "pass"
        report["represents_full_suite"] = True
        diagnostics = reuse_currentness_diagnostics(
            report, vault=tmp_path, suite="full", command=command,
            collect_nodeids=False, collect_nodeid_digest=None,
        )
        assert diagnostics["reusable"] is False
        assert diagnostics["checks"]["execution_evidence"] is False
        path = f"tmp/shard-{index}.json"
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text(json.dumps(report), encoding="utf-8")
        paths.append(path)
    aggregate = build_aggregate_report(tmp_path, shard_paths=paths, suite="full", context=_fixed_context())
    assert aggregate["nodeid_outcome_consistency"]["status"] == "pass"
    assert aggregate["status"] == "fail"
    assert aggregate["represents_full_suite"] is False


@pytest.mark.parametrize("console", [False, True], ids=["python-module", "console-script"])
def test_stored_versions_match_the_process_that_ran_pytest(tmp_path: Path, console: bool) -> None:
    seed_minimal_vault(tmp_path)
    output = tmp_path / "tmp/summary.json"
    output.parent.mkdir(exist_ok=True)
    test = tmp_path / "tests/test_env.py"
    test.parent.mkdir(exist_ok=True)
    test.write_text(
        "import json, platform, pytest\nfrom pathlib import Path\n"
        "def test_env():\n"
        "    Path('tmp/versions.json').write_text(json.dumps([platform.python_version(), pytest.__version__]))\n",
        encoding="utf-8",
    )
    command = (["pytest"] if console else [sys.executable, "-m", "pytest"]) + ["tests/test_env.py"]
    with patch("platform.python_version", return_value="3.10.99"):
        assert summary_main(["--vault", str(tmp_path), "--out", "tmp/summary.json", "--", *command]) == 0
    environment = json.loads(output.read_text())["execution_environment"]
    assert [environment["python_version"], environment["pytest_version"]] == json.loads(
        (tmp_path / "tmp/versions.json").read_text()
    )


@pytest.mark.parametrize("mode", ["option", "module-env", "console-env"])
def test_optimization_binds_reuse_collection_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.delenv("PYTHONOPTIMIZE", raising=False)
    seed_minimal_vault(tmp_path)
    test = tmp_path / "tests/test_mode.py"
    test.parent.mkdir(exist_ok=True)
    test.write_text(
        "import pytest, sys\n"
        "@pytest.mark.parametrize('level', [sys.flags.optimize])\n"
        "def test_mode(level):\n"
        "    if level: pytest.fail('optimized execution')\n",
        encoding="utf-8",
    )
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/report.json"]
    launcher = ["pytest"] if mode == "console-env" else [sys.executable, "-m", "pytest"]
    command = [*launcher, "tests/test_mode.py"]
    assert summary_main([*args, "--", *command]) == 0
    report = tmp_path / "tmp/report.json"
    passing = report.read_bytes()
    if mode == "option":
        command.insert(1, "-O")
    else:
        monkeypatch.setenv("PYTHONOPTIMIZE", "1")
    assert summary_main([*args, "--reuse-only", "--", *command]) == 1
    assert report.read_bytes() == passing

    assert summary_main([*args, "--", *command]) == 1
    optimized = json.loads(report.read_bytes())
    assert optimized["execution_environment"]["python_optimize"] == 1
    assert optimized["counts"]["failed"] == 1
    assert optimized["pytest_collect_nodeid_digest"]["sha256"] == hashlib.sha256(
        b"tests/test_mode.py::test_mode[1]\n"
    ).hexdigest()


@pytest.mark.skipif(pytest.version_tuple < (8, 4), reason="--disable-plugin-autoload was added in pytest 8.4")
@pytest.mark.parametrize("source", ["env-addopts", "env-block-plugin", "ini", "command"])
def test_effective_plugin_autoload_policy_controls_reuse_and_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    test = tmp_path / "test_plugins.py"
    # Keep the node ID fixed. Collection parity alone cannot detect this stale pass.
    test.write_text(
        "def test_plugins(request): assert request.config.pluginmanager.hasplugin('xdist')\n",
        encoding="utf-8",
    )
    (tmp_path / "tmp").mkdir(exist_ok=True)
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\n"
        "def pytest_collection_finish(session):\n"
        "    if session.config.option.collectonly:\n"
        "        loaded = session.config.pluginmanager.hasplugin('xdist')\n"
        "        Path('tmp/collection-plugins').write_text(str(loaded))\n"
        "pytest_collection_finish.llmwiki_probe_safe = True\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", test.name]
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--out", "tmp/report.json"]
    assert summary_main([*args, "--", *command]) == 0
    path = tmp_path / "tmp/report.json"
    passing = path.read_bytes()
    if source == "env-addopts":
        monkeypatch.setenv("PYTEST_ADDOPTS", "--disable-plugin-autoload")
    elif source == "env-block-plugin":
        monkeypatch.setenv("PYTEST_ADDOPTS", "-p no:xdist")
    elif source == "ini":
        (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --disable-plugin-autoload\n")
    else:
        command.insert(3, "--disable-plugin-autoload")
    assert summary_main([*args, "--reuse-only", "--", *command]) == 1
    assert path.read_bytes() == passing
    assert summary_main([*args, "--", *command]) == 1
    report = json.loads(path.read_bytes())
    policy = report["execution_environment"]["plugin_autoload_policy"]
    assert policy["autoload_disabled"] == (source != "env-block-plugin")
    assert report["toolchain_fingerprint"] != json.loads(passing)["toolchain_fingerprint"]
    assert report["pytest_collect_nodeid_digest"]["sha256"] == json.loads(passing)["pytest_collect_nodeid_digest"]["sha256"]
    assert (tmp_path / "tmp/collection-plugins").read_text() == "False"
    assert report["counts"]["failed"] == 1


@pytest.mark.parametrize("registration", ["command", "conftest", "object"])
def test_explicit_plugin_upgrade_invalidates_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registration: str,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    plugins = tmp_path / "plugins"
    package = plugins / "sample_package"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    metadata = plugins / "sample_dist-1.dist-info"
    metadata.mkdir()
    (metadata / "top_level.txt").write_text("sample_package\n")
    (metadata / "METADATA").write_text("Name: sample-dist\nVersion: 1\n")
    (package / "plugin.py").write_text(
        "import pytest\nfrom importlib.metadata import version\n"
        "@pytest.fixture\ndef release(): return version('sample-dist')\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(plugins))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (vault / "test_version.py").write_text("def test_version(release): assert release == '1'\n")
    args = ["--vault", str(vault), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    if registration == "command":
        command.extend(["-p", "sample_package.plugin"])
    elif registration == "object":
        (package / "plugin.py").write_text(
            "class Checks:\n    @staticmethod\n    def pytest_runtest_setup(item): item.release = '1'\n"
        )
        (vault / "test_version.py").write_text("def test_version(request): assert request.node.release == '1'\n")
        (vault / "conftest.py").write_text(
            "from sample_package.plugin import Checks\ndef pytest_configure(config):\n"
            "    config.pluginmanager.register(Checks())\npytest_configure.llmwiki_probe_safe = True\n"
        )
    else:
        (vault / "conftest.py").write_text("pytest_plugins = ['sample_package.plugin']\n")
    assert summary_main([*args, *command]) == 0
    assert summary_main([*args, "--reuse-only", *command]) == 0
    if registration == "object":
        (package / "plugin.py").write_text((package / "plugin.py").read_text().replace("'1'", "'bad'"))
    else:
        (metadata / "METADATA").write_text("Name: sample-dist\nVersion: 2\n")
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert summary_main([*args, *command]) == 1
    assert json.loads((vault / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


def test_collection_keeps_dangling_cache_links_private(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    cache = tmp_path / ".pytest_cache/d/plugin"
    cache.mkdir(parents=True)
    external = tmp_path / "previous-run"
    _symlink(cache / "relative", Path("missing"))
    _symlink(cache / "external", external)
    (tmp_path / "conftest.py").write_text(
        "def pytest_generate_tests(metafunc):\n"
        "    directory = metafunc.config.cache.mkdir('plugin')\n"
        "    for name in ('relative', 'external'):\n"
        "        link = directory / name\n"
        "        assert link.is_symlink() and not link.exists()\n"
        "        link.write_text('new')\n"
        "    assert (directory / 'missing').read_text() == 'new'\n"
        "    metafunc.parametrize('value', ['selected'])\npytest_generate_tests.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_cache.py").write_text("def test_cache(value): pass\n")
    command = [sys.executable, "-m", "pytest"]
    digest = collect_pytest_nodeid_digest(tmp_path, command, timeout_seconds=30)
    assert digest["status"] == "collected"
    assert digest["sha256"] == hashlib.sha256(b"test_cache.py::test_cache[selected]\n").hexdigest()
    assert not external.exists()
    assert not (cache / "missing").exists()
    assert (cache / "relative").is_symlink() and (cache / "external").is_symlink()
    direct = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=30)
    assert direct.returncode == 0, direct.stdout
    assert external.read_text() == (cache / "missing").read_text() == "new"


def test_collection_failure_keeps_live_cache_absent(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "test_broken.py").write_text("raise ValueError('collection failed')\n")
    digest = collect_pytest_nodeid_digest(tmp_path, [sys.executable, "-m", "pytest"], timeout_seconds=30)
    assert digest["status"] == "failed"
    assert not (tmp_path / ".pytest_cache").exists()


@pytest.mark.skipif(pytest.version_tuple < (8, 4), reason="stepwise reset requires pytest 8.4")
def test_stepwise_collection_preserves_live_resume_point(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "pytest.ini").write_text("[pytest]\ncache_dir = state\n")
    (tmp_path / "test_pair.py").write_text("def test_one(): pass\ndef test_two(): assert False\n")
    command = [sys.executable, "-m", "pytest", "--sw"]
    assert subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=30).returncode != 0
    cache = tmp_path / "state/v/cache/stepwise"
    previous = cache.read_bytes()
    assert b"test_pair.py::test_two" in previous
    digest = collect_pytest_nodeid_digest(tmp_path, command, timeout_seconds=30)
    assert digest["sha256"] == hashlib.sha256(b"test_pair.py::test_two\n").hexdigest()
    reset = collect_pytest_nodeid_digest(tmp_path, [*command, "--sw-reset"], timeout_seconds=30)
    assert reset["nodeid_count"] == 2
    assert cache.read_bytes() == previous


def test_worker_collection_matches_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_mode.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "mode = os.getenv('TEST_MODE_LABEL', 'worker') if 'PYTEST_XDIST_WORKER' in os.environ else 'controller'\n"
        "def record(): Path('tmp/executed').touch()\n"
        "globals()['test_' + mode] = record\n"
    )
    # Exercise the effective prefix from configured addopts in both report consumers.
    monkeypatch.setenv("PYTEST_ADDOPTS", "--junit-prefix=ci.workers")
    # The outer test runner may itself use xdist.
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    common = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n", "2"]
    manifest = "tmp/collection.json"
    junit = "tmp/full.xml"
    report = "tmp/full.json"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    assert not (tmp_path / "tmp/executed").exists()
    assert json.loads((tmp_path / manifest).read_bytes())["nodeids"] == ["test_mode.py::test_worker"]
    assert summary_main([*common, "--collection-manifest", manifest, "--out", report,
                         "--junit-xml-path", junit, *command, "--junitxml", junit]) == 0
    assert (tmp_path / "tmp/executed").exists()
    assert b'classname="ci.workers.test_mode"' in (tmp_path / junit).read_bytes()
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", report,
                         "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 0

    run = [*common, "--collection-manifest", manifest, "--out", report,
           "--junit-xml-path", junit, *command, "--junitxml", junit]
    passing_report = (tmp_path / report).read_bytes()
    # Drift before launch rejects the manifest before assigning tests.
    (tmp_path / "tmp/executed").unlink()
    monkeypatch.setenv("TEST_MODE_LABEL", "different")
    with pytest.raises(ValueError, match="outcome marks changed"):
        summary_main(run)
    assert not (tmp_path / "tmp/executed").exists()

    # A later change reaches the workers but cannot replace the passing report.
    monkeypatch.delenv("TEST_MODE_LABEL")

    def switch_and_execute(*args: Any, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs | None]:
        monkeypatch.setenv("TEST_MODE_LABEL", "different")
        return execute_test_command(*args, **kwargs)

    with (
        patch("ops.scripts.test.test_execution_summary.execute_test_command", side_effect=switch_and_execute),
        pytest.raises(ValueError, match="executed pytest inputs differ"),
    ):
        summary_main(run)
    assert (tmp_path / "tmp/executed").exists()
    assert (tmp_path / report).read_bytes() == passing_report
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", report,
                         "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 1


def test_worker_plugin_disagreement_preserves_execution_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    for backend in ("gw0", "gw1"):
        (tmp_path / f"{backend}.py").write_text(f'BACKEND = "{backend}"\n')
    (tmp_path / "test_backends.py").write_text(
        "import os, pytest\nworker = os.environ['PYTEST_XDIST_WORKER']\npytest_plugins = [worker]\n"
        "@pytest.mark.parametrize('case', [1, 2])\n"
        "def test_backend(case, pytestconfig): assert pytestconfig.pluginmanager.get_plugin(worker).BACKEND == worker\n"
    )
    command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n2"]
    args = ["--vault", str(tmp_path), "--suite", "full"]
    run = [*args, "--out", "tmp/run.json"]
    assert summary_main([*run, *command]) == 0
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["returncode"] == 0 and report["counts"]["passed"] == 2
    assert report["toolchain_fingerprint"] == "unavailable" and not report["represents_full_suite"]
    assert summary_main([*run, "--reuse-only", *command]) == 1
    assert summary_main([*args, "--collection-only", "--collect-nodeids", "--out", "tmp/manifest.json", *command]) == 1
    assert not (tmp_path / "tmp/manifest.json").exists()


def test_disagreeing_workers_cannot_issue_collection_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_mode.py").write_text(
        "import os, pytest\nfrom pathlib import Path\n"
        "@pytest.mark.parametrize('worker', [os.getenv('PYTEST_XDIST_WORKER')])\n"
        "def test_mode(worker): Path('tmp/executed').touch()\n"
    )
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--collection-only", "--out", "tmp/collection.json"]
    assert summary_main([*args, "--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n", "2"]) == 1
    assert not (tmp_path / "tmp/collection.json").exists()
    assert not (tmp_path / "tmp/executed").exists()


@pytest.mark.parametrize("registration", ["plugin", "conftest"])
def test_imported_hook_change_invalidates_full_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registration: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    helper = tmp_path / "checks.py"
    helper.write_text("def pytest_runtest_setup(): pass\n")
    plugin = tmp_path / "external_plugin.py" if registration == "plugin" else vault / "conftest.py"
    plugin.write_text("from checks import pytest_runtest_setup\n")
    (vault / "test_ok.py").write_text("def test_ok(): pass\n")
    command = ["--", sys.executable, "-m", "pytest"]
    if registration == "plugin":
        command.extend(["-p", "external_plugin"])
    common = ["--vault", str(vault), "--suite", "full", "--collect-nodeids"]
    manifest, junit = "tmp/collection.json", "tmp/run.xml"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    run = [*common, "--out", "tmp/run.json", "--collection-manifest", manifest, "--junit-xml-path", junit]
    command.extend(["--junitxml", junit])
    assert summary_main([*run, *command]) == 0
    assert summary_main([*run, "--reuse-only", *command]) == 0
    helper.write_text("def pytest_runtest_setup(): raise RuntimeError('setup failed')\n")
    assert summary_main([*run, "--reuse-only", *command]) == 1
    assert summary_main([*common, "--out", "tmp/fresh.json", *command]) == 1
    assert json.loads((vault / "tmp/fresh.json").read_bytes())["counts"]["errors"] == 1


@pytest.mark.parametrize("change", ["unregister", "implementation", "flat_module"])
def test_changed_pytest11_registration_invalidates_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    plugins = tmp_path / "plugins"
    metadata = plugins / "fixture_plugin-1.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: fixture-plugin\nVersion: 1\n")
    if change == "flat_module":
        (plugins / "fixture_plugin.py").write_text("from fixture_helper import enabled\n")
        fixture = plugins / "fixture_helper.py"
        (metadata / "RECORD").write_text("fixture_plugin.py,,\nfixture_helper.py,,\n")
    else:
        package = plugins / "fixture_plugin"
        package.mkdir()
        (package / "__init__.py").write_text("from .fixtures import enabled\n")
        fixture = package / "fixtures.py"
    fixture.write_text("import pytest\n@pytest.fixture\ndef enabled(): return True\n")
    entry = metadata / "entry_points.txt"
    entry.write_text("[pytest11]\nfixture-plugin = fixture_plugin\n")
    monkeypatch.setenv("PYTHONPATH", str(plugins))
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    (vault / "test_plugin.py").write_text(
        "def test_plugin(request, enabled): assert request.config.pluginmanager.hasplugin('fixture-plugin') and enabled\n"
    )
    args = ["--vault", str(vault), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, *command]) == 0
    out = vault / "tmp/run.json"
    passing = out.read_bytes()
    assert summary_main([*args, "--reuse-only", *command]) == 0
    if change == "unregister":
        entry.unlink()
    else:
        fixture.write_text("import pytest\n@pytest.fixture\ndef enabled(): return False\n")
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert out.read_bytes() == passing
    assert summary_main([*args, *command]) == 1
    assert json.loads(out.read_bytes())["counts"]["errors" if change == "unregister" else "failed"] == 1


def test_console_probe_respects_noconftest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_ADDOPTS", "--noconftest")
    (tmp_path / "conftest.py").write_text("raise RuntimeError('this conftest must not load')\n")
    (tmp_path / "test_sample.py").write_text("def test_sample(): pass\n")
    args = ["--vault", str(tmp_path), "--out", "tmp/report.json", "--collect-nodeids"]
    command = ["--", "pytest", "test_sample.py"]
    assert summary_main([*args, *command]) == 0
    report = json.loads((tmp_path / "tmp/report.json").read_text())
    assert report["counts"]["passed"] == 1
    assert report["pytest_collect_nodeid_digest"]["nodeid_count"] == 1
    assert summary_main([*args, "--reuse-only", *command]) == 0


@pytest.mark.parametrize("shard_option", ["--aggregate-from", "--aggregate-dir"])
def test_aggregate_reuse_binds_requested_shards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shard_option: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_result.py").write_text("import os\ndef test_result(): assert os.environ['RESULT'] == 'pass'\n")
    common = ["--vault", str(tmp_path), "--suite", "full"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    for status, code in [("fail", 1), ("pass", 0)]:
        monkeypatch.setenv("RESULT", status)
        assert summary_main([*common, "--out", f"tmp/{status}/shard.json", *cmd]) == code
    aggregate = [*common, "--out", "tmp/aggregate.json", "--aggregate"]

    def source(status: str) -> list[str]:
        directory = f"tmp/{status}"
        return [shard_option, directory if shard_option == "--aggregate-dir" else f"{directory}/shard.json"]

    assert summary_main([*aggregate, *source("pass"), *cmd]) == 0
    assert summary_main([*aggregate, "--reuse-only", *source("pass"), *cmd]) == 0
    passing = (tmp_path / "tmp/aggregate.json").read_bytes()
    assert summary_main([*aggregate, "--reuse-only", *source("fail"), *cmd]) == 1
    assert (tmp_path / "tmp/aggregate.json").read_bytes() == passing
    monkeypatch.setenv("RESULT", "fail")
    assert summary_main([*aggregate, "--reuse-if-current", *source("fail"), *cmd]) == 1
    report = json.loads((tmp_path / "tmp/aggregate.json").read_bytes())
    assert report["counts"]["failed"] == 1


@pytest.mark.parametrize(("artifact", "replace"), [("manifest", False), ("report", False), ("report", True)])
def test_direct_reuse_requires_evidence_after_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str, replace: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_case.py").write_text("def test_case(): pass\n")
    manifest, report = "tmp/collection.json", "tmp/run.json"
    args = ["--vault", str(tmp_path), "--collect-nodeids", "--suite", "full"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, "--collection-only", "--out", manifest, *cmd]) == 0
    direct = [*args, "--collection-manifest", manifest, "--out", report]
    assert summary_main([*direct, *cmd]) == 0
    assert summary_main([*direct, "--reuse-only", *cmd]) == 0
    target = tmp_path / (manifest if artifact == "manifest" else report)
    original = target.read_bytes()

    def change_after_collection(*args, **kwargs):
        current = probe_collected_inputs(*args, **kwargs)
        if replace:
            target.write_bytes(original + b" ")
        else:
            target.unlink(missing_ok=True)
        return current

    with patch("ops.scripts.test.test_execution_command_runtime.probe_collected_inputs", side_effect=change_after_collection):
        assert summary_main([*direct, "--reuse-only", *cmd]) == 1
    if replace:
        assert target.read_bytes().rstrip() == original.rstrip()
        assert target.read_bytes() != original
    else:
        assert not target.exists()


@pytest.mark.parametrize("changed", ["source", "junit"])
def test_aggregate_checks_evidence_after_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "app.py").write_text("VALUE = 1\n")
    (tmp_path / "test_value.py").write_text("from app import VALUE\ndef test_value(): assert VALUE == 1\n")
    common = ["--vault", str(tmp_path), "--suite", "full"]
    cmd = ["--", sys.executable, "-m", "pytest", "--junitxml=tmp/results.xml"]
    direct = [*common, "--out", "tmp/shard.json", "--junit-xml-path", "tmp/results.xml"]
    agg = [*common, "--aggregate", "--out", "tmp/aggregate.json"]
    assert summary_main([*direct, *cmd]) == 0
    assert summary_main([*agg, "--aggregate-from", "tmp/shard.json", *cmd]) == 0
    assert summary_main([*agg, "--reuse-only", *cmd]) == 0

    def change_after_collection(*args, **kwargs):
        current = probe_collected_inputs(*args, **kwargs)
        if changed == "source":
            (tmp_path / "app.py").write_text("VALUE = 200\n")
        else:
            (tmp_path / "tmp/results.xml").write_text("<empty/>")
        return current

    with patch("ops.scripts.test.test_execution_command_runtime.probe_collected_inputs", side_effect=change_after_collection):
        assert summary_main([*agg, "--reuse-only", *cmd]) == 1
    if changed == "source":
        assert summary_main([*direct, *cmd]) == 1
    else:
        assert (tmp_path / "tmp/results.xml").read_text() == "<empty/>"


@pytest.mark.parametrize("tamper", [False, True], ids=["missing", "changed"])
def test_aggregates_require_each_shard_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tamper: bool) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_case.py").write_text("def test_ok(): pass\n")
    command = ["--", sys.executable, "-m", "pytest"]
    args = ["--vault", str(tmp_path), "--suite", "full"]
    manifest, shard = "tmp/manifest.json", "tmp/shard.json"
    assert summary_main([*args, "--collect-nodeids", "--collection-only", "--out", manifest, *command]) == 0
    assert summary_main([*args, "--out", shard, "--collect-nodeids", "--collection-manifest", manifest, *command]) == 0
    combined = "tmp/combined.json"
    aggregate = [*args, "--out", combined, "--aggregate-from", shard, "--aggregate-from", shard]
    assert summary_main([*aggregate, *command]) == 0
    assert summary_main([*args, "--out", combined, "--aggregate", "--reuse-only", *command]) == 0
    path = tmp_path / manifest
    if tamper:
        path.write_bytes(path.read_bytes() + b" ")
    else:
        path.unlink()
    assert summary_main([*args, "--out", combined, "--aggregate", "--reuse-only", *command]) == 1
    for source in (shard, combined):
        rebuilt = "tmp/rebuilt.json"
        assert summary_main([*args, "--out", rebuilt, "--aggregate-from", source]) == 1
        assert not (tmp_path / rebuilt).exists()


def test_aggregate_accepts_different_shard_selections(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_pair.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
    common = ["--vault", str(tmp_path), "--suite", "unit"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*common, "--out", "tmp/one.json", *cmd, "test_pair.py::test_one"]) == 0
    assert summary_main([*common, "--out", "tmp/two.json", *cmd, "test_pair.py", "-k", "two"]) == 0
    assert summary_main([*common, "--aggregate-from", "tmp/one.json", "--aggregate-from", "tmp/two.json",
                         "--out", "tmp/aggregate.json"]) == 0
    report = json.loads((tmp_path / "tmp/aggregate.json").read_bytes())
    assert report["counts"]["passed"] == 2
    assert report["execution_environment"]["configured_selection"]
    assert not report["represents_full_suite"]


@pytest.mark.parametrize("flags", [[], ["-E"], ["-I"]], ids=["normal", "ignore-environment", "isolated"])
def test_reuse_checks_effective_python_search_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str]) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    for directory, valid in [("v1", True), ("v2", False)]:
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "case_adapter.py").write_text(f"valid = {valid}\n")
    (tmp_path / "test_case.py").write_text(
        "from importlib.util import find_spec\ndef test_case():\n"
        "    if find_spec('case_adapter'):\n        from case_adapter import valid\n        assert valid\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full"]
    run = [*args, "--out", "tmp/full.json"]
    agg = [*args, "--out", "tmp/agg.json"]
    cmd = ["--", sys.executable, *flags, "-m", "pytest"]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(("v1", "v2")))
    assert summary_main([*run, *cmd]) == 0
    assert summary_main([*agg, "--aggregate-from", "tmp/full.json", *cmd]) == 0
    for paths, code in [(("v1", "v2"), 0), (("v2", "v1"), 0 if flags else 1)]:
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))
        assert summary_main([*run, "--reuse-only", *cmd]) == code
        assert summary_main([*agg, "--aggregate", "--reuse-only", *cmd]) == code
    assert summary_main([*run, *cmd]) == (0 if flags else 1)


@pytest.mark.parametrize(("mark", "outcome"), [
    ("xfail(raises=() if changed else None)", "failed"),
    ("skipif(True, reason=None if changed else 'optional')", "errors"),
], ids=["empty-raises", "invalid-reason"])
def test_mark_change_rejects_cached_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mark: str, outcome: str) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_case.py").write_text(
        "import os, pytest\nchanged = os.environ['CASE_MODE'] == 'changed'\ndef test_ok(): pass\n"
        f"@pytest.mark.{mark}\ndef test_case(): raise ValueError('failed')\n"
    )
    run = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    monkeypatch.setenv("CASE_MODE", "original")
    assert summary_main([*run, *cmd]) == 0
    assert summary_main([*run, "--reuse-only", *cmd]) == 0
    monkeypatch.setenv("CASE_MODE", "changed")
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert summary_main([*run, *cmd]) == 1
    assert json.loads((tmp_path / "tmp/run.json").read_bytes())["counts"][outcome] == 1


def test_partial_aggregate_checks_requested_selection(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "test_pair.py").write_text("def test_first(): pass\ndef test_second(): assert False\ndef test_third(): pass\n")
    command = ["--", sys.executable, "-m", "pytest", "-k"]
    args = ["--vault", str(tmp_path), "--suite", "fast"]
    shard, aggregate = "tmp/shard.json", "tmp/aggregate.json"
    assert summary_main([*args, "--out", shard, *command, "first"]) == 0
    assert summary_main([*args, "--aggregate-from", shard, "--out", aggregate]) == 0
    passing = (tmp_path / aggregate).read_bytes()
    reuse = [*args, "--aggregate", "--reuse-only", "--out", aggregate]
    assert summary_main([*reuse, *command, "first"]) == 0
    assert summary_main([*reuse, *command, "second"]) == 1
    assert (tmp_path / aggregate).read_bytes() == passing
    assert summary_main([*args, "--aggregate-from", shard, "--out", aggregate, *command, "second"]) == 1
    assert (tmp_path / aggregate).read_bytes() == passing
    assert summary_main([*args, "--out", "tmp/third.json", *command, "third"]) == 0
    assert summary_main([*args, "--aggregate-from", shard, "--aggregate-from", "tmp/third.json", "--out", aggregate]) == 0
    assert summary_main([*reuse, *command, "first"]) == 1
    assert summary_main([*args, "--out", shard, *command, "second"]) == 1


def test_startup_hook_selection_binds_full_suite_and_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "selector.py").write_text(
        "import os\ndef pytest_load_initial_conftests(args): args.append(os.environ['SELECTED_TEST'])\n"
        "pytest_load_initial_conftests.llmwiki_probe_safe = True\n"
    )
    (tmp_path / "test_pass.py").write_text("def test_ok(): pass\n")
    (tmp_path / "test_fail.py").write_text("def test_bad(): assert False\n")
    monkeypatch.setenv("SELECTED_TEST", "test_pass.py")
    common = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "selector"]
    manifest, shard, junit = "tmp/manifest.json", "tmp/shard.json", "tmp/run.xml"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    assert json.loads((tmp_path / manifest).read_bytes())["selection_kind"] == "selector_subset"
    args = [*common, "--out", shard, "--collection-manifest", manifest, "--junit-xml-path", junit]
    run = [*command, "--junitxml", junit]
    assert summary_main([*args, *run]) == 0
    assert not json.loads((tmp_path / shard).read_bytes())["represents_full_suite"]
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", shard,
                         "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 1
    monkeypatch.setenv("SELECTED_TEST", "test_fail.py")
    assert summary_main([*args, "--reuse-only", *run]) == 1
    assert summary_main([*common, "--out", shard, *command]) == 1
    assert json.loads((tmp_path / shard).read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize(("selector", "file_pattern"), [
    ("tmp/cases", "test_*.py"), ("@outer.args", "test_*.py"), ("tmp/cases", "check_*.py"),
])
def test_partial_aggregate_rechecks_selected_directory_contents(tmp_path: Path, selector: str, file_pattern: str) -> None:
    seed_minimal_vault(tmp_path)
    target = tmp_path / "tmp/cases" / file_pattern.replace("*", "local")
    target.parent.mkdir(parents=True)
    target.write_text("def test_local(): pass\n")
    if selector.startswith("@"):
        (tmp_path / "inner.args").write_text("-q\ntmp/cases\n")
        (tmp_path / "outer.args").write_text("@inner.args\n")
    command = ["--", sys.executable, "-m", "pytest", selector]
    if file_pattern.startswith("check"):
        command.extend(["-o", f"python_files={file_pattern}"])
    args = ["--vault", str(tmp_path), "--suite", "fast"]
    shard, aggregate = "tmp/shard.json", "tmp/aggregate.json"
    assert summary_main([*args, "--out", shard, *command]) == 0
    fingerprints = json.loads((tmp_path / shard).read_bytes())["test_target_fingerprints"]
    assert [item["path"] for item in fingerprints] == [target.relative_to(tmp_path).as_posix()]
    build = [*args, "--aggregate-from", shard, "--out", aggregate]
    assert summary_main([*build, *command]) == 0
    reuse = [*args, "--aggregate", "--reuse-only", "--out", aggregate, *command]
    assert summary_main(reuse) == 0
    new_file = target.with_name(file_pattern.replace("*", "extra"))
    new_file.write_text("def test_extra(): assert False\n")
    assert summary_main(reuse) == 1
    new_file.unlink()
    target.write_text("def test_local(): assert False\n")
    assert summary_main(reuse) == 1
    assert summary_main([*args, "--out", shard, "--reuse-only", *command]) == 1
    assert summary_main([*build, *command]) == 1
    assert summary_main(build) == 1
    assert summary_main([*args, "--out", shard, *command]) == 1


@pytest.mark.parametrize("source", ["testpaths", "pyargs", "new_plugin", "nested_conftest", "imported_fixture", "imported_test", "inherited_test"])
def test_reuse_rechecks_collected_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    cases = vault / "tmp/cases/nested"
    cases.mkdir(parents=True)
    package = tmp_path / "extsuite"
    package.mkdir()
    (package / "__init__.py").touch()
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    command = ["--", sys.executable, "-m", "pytest"]
    target = cases / "test_sample.py"
    (vault / "pytest.ini").write_text("[pytest]\ntestpaths = tmp/cases\n")
    changed = target
    replacement = "def test_sample(): assert False\n"
    if source == "pyargs":
        command.extend(["--pyargs", "extsuite.test_external"])
        changed = target = package / "test_external.py"
    if source == "new_plugin":
        target.write_text(
            "from importlib.util import find_spec\n"
            "if find_spec('extsuite.optional'):\n    pytest_plugins = ['extsuite.optional']\n"
            "def test_sample(request): assert not request.config.pluginmanager.hasplugin('extsuite.optional')\n"
        )
        changed = package / "optional.py"
        replacement = "# optional plugin now available\n"
    elif source == "inherited_test":
        changed = vault / "tmp/backend"
        changed.write_text("ok")
        replacement = "broken"
        target.write_text(
            "from pathlib import Path\n"
            "class Working:\n    def test_backend(self): pass\n"
            "class Broken:\n    def test_backend(self): assert False\n"
            "class TestContract(Working if Path('tmp/backend').read_text() == 'ok' else Broken): pass\n"
        )
    elif source == "imported_test":
        target.write_text("from extsuite.contract import test_sample\n")
        changed = package / "contract.py"
        changed.write_text("def test_sample(): pass\n")
    elif source == "imported_fixture":
        (cases / "conftest.py").write_text("from extsuite.fixtures import database\n")
        target.write_text("def test_sample(database): assert database == 42\n")
        changed = package / "fixtures.py"
        fixture = "import pytest\n@pytest.fixture\ndef database(): return "
        changed.write_text(fixture + "42\n")
        replacement = fixture + "123\n"
    elif source == "nested_conftest":
        command.append("tmp/cases")
        target.write_text("def test_sample(value): assert value\n")
        changed = cases / "conftest.py"
        fixture = "import pytest\n@pytest.fixture\ndef value(): return "
        changed.write_text(fixture + "True\n")
        replacement = fixture + "False\n"
    else:
        target.write_text("def test_sample(): pass\n")
    full = source in {"testpaths", "new_plugin", "imported_fixture", "imported_test", "inherited_test"}
    args = ["--vault", str(vault), "--suite", "full" if full else "unit"]
    direct = [*args, "--out", "tmp/run.json"]
    aggregate = [*args, "--out", "tmp/aggregate.json"]
    if full:
        manifest, junit = "tmp/collection.json", "tmp/results.xml"
        assert summary_main([*args, "--collect-nodeids", "--collection-only", "--out", manifest, *command]) == 0
        direct += ["--collect-nodeids", "--collection-manifest", manifest, "--junit-xml-path", junit]
        command += ["--junitxml", junit]
    assert summary_main([*direct, *command]) == 0
    if full:
        assert summary_main(["--vault", str(vault), "--validate-full-suite-sidecars", "--full-summary", "tmp/run.json",
                             "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
    reuse = [[*direct, "--reuse-only", *command], [*aggregate, "--aggregate", "--reuse-only", *command]]
    for request in reuse:
        assert summary_main(request) == 0
    changed.write_text(replacement)
    # Run the same pytest selection while preserving the JUnit bound to the cached pass.
    fresh = subprocess.run([*command[1:], "--junitxml", "tmp/fresh.xml"], cwd=vault, capture_output=True, timeout=30)
    assert fresh.returncode == 1 and b"1 failed" in fresh.stdout
    for request in reuse:
        assert summary_main(request) == 1


@pytest.mark.parametrize("operation", ["execution", "reuse"])
def test_pass_cannot_be_published_for_a_changed_source_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    module = tmp_path / "app.py"
    module.write_text("VALUE = 1\n")
    (tmp_path / "test_app.py").write_text("from app import VALUE\ndef test_value(): assert VALUE == 1\n")
    run = ["--vault", str(tmp_path), "--suite", "full", "--out", "tmp/run.json"]
    cmd = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*run, *cmd]) == 0
    stored = tmp_path / "tmp/run.json"
    original = stored.read_bytes()

    def change_during_probe(*args, **kwargs):
        current = probe_collected_inputs(*args, **kwargs)
        module.write_text("VALUE = 200\n")
        return current

    def change_after_check(*args, **kwargs):
        module.write_text("VALUE = 200\n")
        return build_reused_report(*args, **kwargs)

    if operation == "execution":
        target, action, flags = "probe_collected_inputs", change_during_probe, []
    else:
        target, action, flags = "build_reused_report", change_after_check, ["--reuse-if-current"]
    with (
        patch(f"ops.scripts.test.test_execution_summary.{target}", side_effect=action),
        pytest.raises(ValueError, match="source tree"),
    ):
        summary_main([*run, *flags, *cmd])
    assert stored.read_bytes() == original
    assert module.read_text() == "VALUE = 200\n"
    assert summary_main([*run, "--reuse-only", *cmd]) == 1
    assert summary_main([*run, *cmd]) == 1
    assert json.loads(stored.read_bytes())["counts"]["failed"] == 1


def test_execution_cannot_certify_a_newly_changed_collection(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    cases = tmp_path / "tmp/cases"
    cases.mkdir(parents=True)
    (cases / "test_create.py").write_text(
        "from pathlib import Path\ndef test_create():\n"
        "    Path('tmp/cases/test_extra.py').write_text('def test_extra(): assert False')\n"
    )
    with pytest.raises(ValueError, match="collection inputs changed"):
        summary_main(["--vault", str(tmp_path), "--out", "tmp/run.json", "--", sys.executable, "-m", "pytest", "tmp/cases"])
    assert not (tmp_path / "tmp/run.json").exists()


@pytest.mark.parametrize("pattern", ["test_examples.txt", "examples.rst", "test_namespace.txt"])
def test_directory_doctest_changes_invalidate_reuse(tmp_path: Path, pattern: str, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    target = tmp_path / "tmp/cases" / pattern
    target.parent.mkdir(parents=True)
    namespace = pattern == "test_namespace.txt"
    if namespace:
        monkeypatch.setenv("ANSWER", "42")
        (target.parent / "conftest.py").write_text(
            "import os, pytest\ndef factory(value):\n    @pytest.fixture\n    def answer(): return value\n    return answer\n"
            "answer = factory(int(os.environ['ANSWER']))\n@pytest.fixture\ndef doctest_namespace(answer): return {'answer': answer}\n"
        )
    target.write_text(">>> answer\n42\n" if namespace else ">>> 6 * 7\n42\n")
    command = ["--", sys.executable, "-m", "pytest", "tmp/cases"]
    if pattern.endswith(".rst"):
        command.append("--doctest-glob=*.rst")
    args = ["--vault", str(tmp_path), "--suite", "fast"]
    direct = [*args, "--out", "tmp/run.json"]
    aggregate = [*args, "--out", "tmp/aggregate.json"]
    assert summary_main([*direct, *command]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 0
    if namespace:
        monkeypatch.setenv("ANSWER", "41")
    else:
        target.write_text(">>> 6 * 7\n41\n")
    assert summary_main([*direct, "--reuse-only", *command]) == 1
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 1
    assert summary_main([*direct, *command]) == 1


def test_aggregate_hash_binds_validated_shard_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ops.scripts.test import test_execution_aggregate_runtime as aggregate

    seed_minimal_vault(tmp_path)
    (tmp_path / "test_pass.py").write_text("def test_pass(): pass\n")
    path = tmp_path / "tmp/shard.json"
    args = ["--vault", str(tmp_path), "--suite", "unit"]
    command = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, "--out", str(path), *command]) == 0
    passing = path.read_bytes()
    failed = json.loads(passing)
    failed.update(status="fail", returncode=1)
    validate = aggregate.validate_or_raise

    def replace_after_validation(*args: Any, **kwargs: Any) -> None:
        validate(*args, **kwargs)
        path.write_text(json.dumps(failed))

    monkeypatch.setattr(aggregate, "validate_or_raise", replace_after_validation)
    report = build_aggregate_report(tmp_path, shard_paths=["tmp/shard.json"], suite="unit")
    assert report["status"] == "pass"
    assert report["input_fingerprints"]["shard_1"] == hashlib.sha256(passing).hexdigest()
    assert json.loads(path.read_bytes())["status"] == "fail"
    out = tmp_path / "tmp/aggregate.json"
    out.write_text(json.dumps(report))
    assert summary_main([*args, "--out", str(out), "--aggregate", "--reuse-only", *command]) == 1


@pytest.mark.parametrize("distributed", [False, True])
def test_collected_module_plugins_bind_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, distributed: bool) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    fixture = plugins / "late_fixture.py"
    fixture.write_text("import pytest\n@pytest.fixture\ndef value(): return 42\n")
    monkeypatch.setenv("PYTHONPATH", str(plugins))
    declaration = "pytest_plugins = ['late_fixture']"
    if not distributed:
        declaration = f"import sys\nif '--collect-only' not in sys.argv:\n    {declaration}"
    (vault / "test_value.py").write_text(
        f"{declaration}\nfrom importlib.util import find_spec\n"
        "def test_value(value, monkeypatch, tmp_path):\n"
        "    (tmp_path / 'only_in_new_cwd.py').touch()\n"
        "    monkeypatch.chdir(tmp_path)\n"
        "    assert find_spec('only_in_new_cwd') is None\n"
        "    assert value == 42\n"
    )
    args = ["--vault", str(vault), "--suite", "full"]
    direct = [*args, "--out", "tmp/run.json"]
    aggregate = [*args, "--out", "tmp/aggregate.json"]
    command = ["--", sys.executable, "-m", "pytest"]
    if distributed:
        command.extend(["-p", "xdist.plugin", "-n", "2"])
        manifest = "tmp/collection.json"
        assert summary_main([*args, "--collect-nodeids", "--collection-only", "--out", manifest, *command]) == 0
        direct.extend(["--collect-nodeids", "--collection-manifest", manifest])
    assert summary_main([*direct, *command]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
    assert summary_main([*direct, "--reuse-only", *command]) == 0
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 0
    fixture.write_text("import pytest\n@pytest.fixture\ndef value(): return -1_000\n")
    assert summary_main([*direct, "--reuse-only", *command]) == 1
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 1
    if distributed:
        with pytest.raises(ValueError, match="launcher fingerprint mismatch"):
            summary_main([*direct, *command])
    assert summary_main([*args, "--out", "tmp/fresh.json", *command]) == 1
    assert json.loads((vault / "tmp/fresh.json").read_bytes())["counts"]["failed"] == 1


def test_timeout_with_late_plugin_preserves_failure_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "late_fixture.py").write_text("import pytest\n@pytest.fixture\ndef delay(): return 60\n")
    (tmp_path / "test_timeout.py").write_text(
        "import time\nfrom pathlib import Path\npytest_plugins = ['late_fixture']\n"
        "def test_wait(delay):\n    Path('tmp/started').touch()\n    time.sleep(delay)\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest"]
    manifest = "tmp/collection.json"
    assert summary_main([*args, "--collection-only", "--out", manifest, *command]) == 0
    run = [*args, "--collection-manifest", manifest, "--out", "tmp/run.json", "--timeout-seconds", "3"]
    assert summary_main([*run, *command]) == 1
    assert (tmp_path / "tmp/started").exists()
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["timed_out"] and report["status"] == "timeout"
    assert not report["represents_full_suite"]
    assert report["toolchain_fingerprint"] == "unavailable"
    assert summary_main([*run, "--reuse-only", *command]) == 1


def test_editable_top_level_helper_binds_direct_and_aggregate_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    # Installed layout of a setuptools editable wheel with two py-modules.
    src = tmp_path / "src"
    src.mkdir()
    (src / "editable_plugin.py").write_text(
        "import pytest\n@pytest.fixture\ndef release():\n    from editable_helper import value\n    return value\n"
    )
    helper = src / "editable_helper.py"
    helper.write_text("value = True\n")
    site = tmp_path / "site"
    metadata = site / "example-1.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: example\nVersion: 1\n")
    (metadata / "direct_url.json").write_text(json.dumps({"url": src.as_uri(), "dir_info": {"editable": True}}))
    (metadata / "top_level.txt").write_text("editable_plugin\neditable_helper\n")
    (site / "__editable__.example-1.pth").write_text(str(src))
    (metadata / "RECORD").write_text("__editable__.example-1.pth,,\nexample-1.dist-info/METADATA,,\n")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(site), str(src)]))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (vault / "test_example.py").write_text("def test_release(release): assert release\n")
    common = ["--vault", str(vault), "--suite", "unit"]
    run = [*common, "--out", "tmp/run.json"]
    aggregate = [*common, "--out", "tmp/aggregate.json"]
    cmd = ["--", sys.executable, "-m", "pytest", "-p", "editable_plugin"]
    assert summary_main([*run, *cmd]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *cmd]) == 0
    for value, expected in [(True, 0), (False, 1)]:
        helper.write_text(f"value = {value}\n")
        assert summary_main([*run, "--reuse-only", *cmd]) == expected
        assert summary_main([*aggregate, "--aggregate", "--reuse-only", *cmd]) == expected
    assert summary_main([*run, "--reuse-if-current", *cmd]) == 1
    assert json.loads((vault / "tmp/run.json").read_bytes())["counts"]["failed"] == 1
    # With no import ownership metadata the installed sources cannot be bound.
    helper.write_text("value = True\n")
    (metadata / "top_level.txt").unlink()
    assert summary_main([*run, *cmd]) == 0
    assert summary_main([*run, "--reuse-only", *cmd]) == 1



@pytest.mark.parametrize("linked", [False, True], ids=["namespace", "linked-package"])
def test_plugin_sibling_invalidates_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    namespace = tmp_path / "plugins/acme"
    namespace.mkdir(parents=True)
    (namespace / "plugin.py").write_text(
        "import pytest\n@pytest.fixture\ndef enabled():\n    from .helpers import flag\n    return flag\n"
    )
    if linked:
        (namespace / "__init__.py").touch()
        helpers = tmp_path / "external"
        helpers.mkdir()
        _symlink(namespace / "helpers", helpers, directory=True)
        _symlink(helpers / "cycle", namespace, directory=True)
        helper = helpers / "__init__.py"
    else:
        helper = namespace / "helpers.py"
    helper.write_text("flag = True\n")
    monkeypatch.setenv("PYTHONPATH", str(namespace.parent))
    (vault / "test_flag.py").write_text("def test_flag(enabled): assert enabled\n")
    common = ["--vault", str(vault)]
    args = [*common, "--out", "tmp/run.json"]
    aggregate = [*common, "--out", "tmp/aggregate.json"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "acme.plugin"]
    assert summary_main([*args, *command]) == 0
    assert summary_main([*aggregate, "--aggregate-from", "tmp/run.json", *command]) == 0
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 0
    assert summary_main([*args, "--reuse-only", *command]) == 0
    helper.write_text("flag = False\n")
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert summary_main([*aggregate, "--aggregate", "--reuse-only", *command]) == 1
    assert summary_main([*args, *command]) == 1
    assert json.loads((vault / "tmp/run.json").read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("nested", [False, True], ids=["single-wrapper", "nested-wrappers"])
def test_same_file_wrapper_capture_invalidates_passing_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("WRAPPER_ENABLED", "1")
    (tmp_path / "test_wrapped.py").write_text(
        "import os\nfrom functools import wraps\n"
        "def gate(fn):\n"
        "    enabled = os.getenv('WRAPPER_ENABLED') == '1'\n"
        "    @wraps(fn)\n"
        "    def wrapped():\n"
        "        assert enabled\n"
        "        return fn()\n"
        "    return wrapped\n"
        "def forward(fn):\n"
        "    @wraps(fn)\n"
        "    def wrapped(): return fn()\n"
        "    return wrapped\n"
        + ("@forward\n" if nested else "")
        + "@gate\ndef test_ok(): pass\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    shard, aggregate = "tmp/shard.json", "tmp/aggregate.json"
    command = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, "--out", shard, *command]) == 0
    assert summary_main([*args, "--out", aggregate, "--aggregate-from", shard, *command]) == 0
    assert summary_main([*args, "--out", shard, "--reuse-only", *command]) == 0
    assert summary_main([*args, "--out", aggregate, "--aggregate", "--reuse-only", *command]) == 0
    monkeypatch.setenv("WRAPPER_ENABLED", "0")
    assert summary_main([*args, "--out", shard, "--reuse-only", *command]) == 1
    assert summary_main([*args, "--out", aggregate, "--aggregate", "--reuse-only", *command]) == 1
    assert summary_main([*args, "--out", shard, *command]) == 1
    assert json.loads((tmp_path / shard).read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("setting", ["hypothesis", "bytecode", "hashseed"])
def test_runtime_setting_invalidates_passing_summary_and_aggregate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str,
) -> None:
    seed_minimal_vault(tmp_path)
    if setting == "bytecode":
        monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
        (tmp_path / "test_flags.py").write_text("import sys\ndef test_flags(): assert sys.dont_write_bytecode\n")
    elif setting == "hashseed":
        monkeypatch.setenv("PYTHONHASHSEED", "1")
        expected = int(subprocess.check_output([sys.executable, "-c", "print(hash('example'))"]))
        (tmp_path / "test_hash.py").write_text(f"def test_hash(): assert hash('example') == {expected}\n")
    else:
        monkeypatch.setenv("PYTHONPATH", str(REPO_ROOT))
        monkeypatch.setenv("LLMWIKI_MAKE_PYTEST_ENTRYPOINT", "1")
        monkeypatch.setenv("LLMWIKI_HYPOTHESIS_MAX_EXAMPLES", "1")
        (tmp_path / "conftest.py").write_text("from tests.conftest import pytest_configure\n")
        (tmp_path / "test_budget.py").write_text(
            "from hypothesis import given, strategies as st\n"
            "@given(st.booleans())\ndef test_budget(flag): assert not flag\n"
        )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    shard, aggregate = "tmp/shard.json", "tmp/aggregate.json"
    command = ["--", sys.executable, "-m", "pytest"]
    assert summary_main([*args, "--out", shard, *command]) == 0
    assert summary_main([*args, "--out", aggregate, "--aggregate-from", shard, *command]) == 0
    reuse = [*args, "--out", shard, "--reuse-only", *command]
    assert summary_main(reuse) == 0
    if setting == "bytecode":
        monkeypatch.delenv("PYTHONDONTWRITEBYTECODE")
    elif setting == "hashseed":
        monkeypatch.setenv("PYTHONHASHSEED", "2")
    else:
        monkeypatch.setenv("LLMWIKI_HYPOTHESIS_MAX_EXAMPLES", "100")
    assert summary_main(reuse) == 1
    assert summary_main([*args, "--out", aggregate, "--aggregate", "--reuse-only", *command]) == 1
    assert summary_main([*args, "--out", shard, *command]) == 1
    assert json.loads((tmp_path / shard).read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("disable", [["--noconftest"], ["-p", "no:unittest"]])
def test_disabled_collection_cannot_certify_full_suite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool, disable: list[str],
) -> None:
    seed_minimal_vault(tmp_path)
    if disable == ["--noconftest"]:
        (tmp_path / "conftest.py").write_text(
            "def pytest_generate_tests(metafunc): metafunc.parametrize('value', [0, 1], indirect=True)\npytest_generate_tests.llmwiki_probe_safe = True\n"
        )
        (tmp_path / "test_value.py").write_text(
            "import pytest\n@pytest.fixture\ndef value(request): return getattr(request, 'param', 0)\n"
            "def test_value(value): assert value == 0\n"
        )
    else:
        (tmp_path / "test_value.py").write_text(
            "import unittest\ndef test_pass(): pass\n"
            "class Case(unittest.TestCase):\n    def test_fail(self): self.fail()\n"
        )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest"]
    manifest, shard, junit = "tmp/manifest.json", "tmp/shard.json", "tmp/run.xml"
    assert summary_main([*args, "--out", shard, *command]) == 1
    assert json.loads((tmp_path / shard).read_bytes())["counts"]["failed"] == 1
    if configured:
        monkeypatch.setenv("PYTEST_ADDOPTS", " ".join(disable))
    else:
        command.extend(disable)
    assert summary_main([*args, "--collection-only", "--out", manifest, *command]) == 0
    assert json.loads((tmp_path / manifest).read_bytes())["selection_kind"] == "selector_subset"
    assert summary_main([*args, "--out", shard, "--collection-manifest", manifest,
                         "--junit-xml-path", junit, *command, "--junitxml", junit]) == 0
    assert not json.loads((tmp_path / shard).read_bytes())["represents_full_suite"]
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", shard,
                         "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 1


def test_xdist_reports_worker_optimization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTHONOPTIMIZE", raising=False)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    (tmp_path / "test_flags.py").write_text(
        "import sys\nfrom pathlib import Path\ndef test_flags(): Path('tmp/opt').write_text(str(sys.flags.optimize))\n"
    )
    args = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids", "--out", "tmp/shard.json"]
    command = ["--", sys.executable, "-O", "-m", "pytest", "-p", "xdist.plugin", "-n", "1"]
    assert summary_main([*args, *command]) == 0
    assert (tmp_path / "tmp/opt").read_text() == "0"
    report = json.loads((tmp_path / "tmp/shard.json").read_bytes())
    assert report["represents_full_suite"] and report["execution_environment"]["python_optimize"] == 0
    (tmp_path / "tmp/opt").unlink()
    with patch("ops.scripts.test.test_execution_command_runtime.probe_collected_inputs", wraps=probe_collected_inputs) as collect:
        assert summary_main([*args, "--reuse-only", *command]) == 0
        collect.assert_called_once()
    assert not (tmp_path / "tmp/opt").exists()


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX worker interpreter wrapper")
def test_xdist_worker_launcher_change_invalidates_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    monkeypatch.delenv("PYTHONOPTIMIZE", raising=False)
    (tmp_path / "test_flags.py").write_text("import sys\ndef test_flags(): assert sys.flags.optimize == 0\n")
    wrapper = tmp_path / "tmp/worker-python"
    wrapper.parent.mkdir(exist_ok=True)
    wrapper.write_text('#!/bin/sh\nexec "$TEST_PYTHON" "$@"\n')
    wrapper.chmod(0o755)
    args = ["--vault", str(tmp_path), "--out", "tmp/shard.json"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "--dist=load", "--tx=popen//python=tmp/worker-python"]
    assert summary_main([*args, *command]) == 0
    assert summary_main([*args, "--reuse-only", *command]) == 0
    wrapper.write_text('#!/bin/sh\nexec "$TEST_PYTHON" -O "$@"\n')
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert summary_main([*args, *command]) == 1
    report = json.loads((tmp_path / "tmp/shard.json").read_bytes())
    assert report["counts"]["failed"] == 1 and report["execution_environment"]["python_optimize"] == 1


@pytest.mark.parametrize("worker_disabled", [False, True])
def test_xdist_policy_accounts_for_worker_autoload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worker_disabled: bool) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "" if worker_disabled else "1")
    (tmp_path / "test_policy.py").write_text(
        f"def test_policy(pytestconfig): assert pytestconfig.pluginmanager.hasplugin('hypothesispytest') is {not worker_disabled}\n"
    )
    cmd = ["--", sys.executable, "-m", "pytest", "-p", "xdist", "--dist=load",
           "--tx=popen//env:PYTEST_DISABLE_PLUGIN_AUTOLOAD=" + ("1" if worker_disabled else "")]
    args = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    assert summary_main([*args, *cmd]) == 0
    policy = json.loads((tmp_path / "tmp/run.json").read_bytes())["execution_environment"]["plugin_autoload_policy"]
    assert not policy["autoload_disabled"]
    assert policy["policy"] == "custom"
    assert summary_main([*args, "--reuse-only", *cmd]) == 0


def test_xdist_resolved_worker_count_binds_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "1")
    (tmp_path / "test_workers.py").write_text(
        "import os\ndef test_count(): assert os.environ['PYTEST_XDIST_WORKER_COUNT'] == '1'\n"
    )
    args = ["--vault", str(tmp_path), "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "xdist.plugin", "-n", "auto"]
    assert summary_main([*args, *command]) == 0
    assert summary_main([*args, "--reuse-only", *command]) == 0
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "2")
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert summary_main([*args, *command]) == 1


def test_collection_probes_use_requested_timeout(tmp_path: Path) -> None:
    from ops.scripts.test.test_execution_command_runtime import _observe_pytest

    seed_minimal_vault(tmp_path)
    (tmp_path / "test_local.py").write_text("def test_local(): pass\n")
    with patch("ops.scripts.test.test_execution_command_runtime._observe_pytest", wraps=_observe_pytest) as observe:
        assert summary_main(["--vault", str(tmp_path), "--collect-timeout-seconds", "60", "--collect-nodeids",
                             "--collection-only", "--out", "tmp/manifest.json", "--", sys.executable, "-m", "pytest"]) == 0
    assert [(call.args[-2], call.args[-1]) for call in observe.call_args_list] == [
        ("runtime", 60), ("collection", 60), ("runtime", 60), ("inputs", 60),
    ]


@pytest.mark.parametrize("prefix", ["", "ci"])
def test_bracketed_directory_junit_matches_launcher(tmp_path: Path, prefix: str) -> None:
    seed_minimal_vault(tmp_path)
    target = tmp_path / "tests/[slug]/test_route.py"
    target.parent.mkdir(parents=True)
    target.write_text("def test_index(): pass\n")
    common = ["--vault", str(tmp_path), "--suite", "full", "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest"]
    if prefix:
        command.extend(["--junit-prefix", prefix])
    manifest, shard, junit = "tmp/manifest.json", "tmp/shard.json", "tmp/result.xml"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    assert summary_main([*common, "--out", shard, "--collection-manifest", manifest,
                         "--junit-xml-path", junit, *command, "--junitxml", junit]) == 0
    assert summary_main(["--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", shard,
                         "--full-collection-manifest", manifest, "--junit-xml-path", junit]) == 0


def test_full_make_reuse_checks_requested_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.delenv("PYTHONWARNINGS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "test_warn.py").write_text("import warnings\ndef test_warn(): warnings.warn('warn')\n")
    common = ["--vault", str(tmp_path), "--suite", "full"]
    command = ["--", sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    shard = "tmp/shard.json"
    report = "tmp/aggregate.json"
    assert summary_main([*common, "--out", shard, "--collect-nodeids", *command]) == 0
    assert summary_main([*common, "--out", report, "--aggregate-from", shard]) == 0
    candidate = tmp_path / "tmp/candidate.json"
    make = ["make", "-s", f"VAULT={tmp_path}", f"PYTHON={sys.executable}",
            f"PYTHONDONTWRITEBYTECODE={os.getenv('PYTHONDONTWRITEBYTECODE', '')}",
            "TEST_EXECUTION_SUMMARY_FULL_PYTEST_FLAGS=-p no:cacheprovider",
            f"TEST_EXECUTION_SUMMARY_FULL_REUSE_FROM={report}",
            f"TEST_EXECUTION_SUMMARY_FULL_CANDIDATE_OUT={candidate}"]
    check = "test-execution-summary-full-current-check"
    before = (tmp_path / report).read_bytes()
    assert subprocess.run([*make, check], cwd=REPO_ROOT, capture_output=True, timeout=30).returncode == 0
    monkeypatch.setenv("PYTHONWARNINGS", "error")
    for target in (check, "test-execution-summary-full-revision-rebind"):
        result = subprocess.run([*make, target], cwd=REPO_ROOT, capture_output=True, timeout=30)
        assert result.returncode != 0 and b"not_current:toolchain_fingerprint" in result.stdout
    assert (tmp_path / report).read_bytes() == before
    assert not candidate.exists()
    assert summary_main([*common, "--out", shard, "--collect-nodeids", *command]) == 1
    assert json.loads((tmp_path / shard).read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("source", ["environment", "nested-argfile"])
def test_warning_environment_invalidates_passing_evidence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    monkeypatch.delenv("PYTHONWARNINGS", raising=False)
    (vault / "test_warning.py").write_text(
        "import warnings\ndef test_warning(): warnings.warn('review regression', UserWarning)\n"
    )
    args = ["--vault", str(vault), "--collect-nodeids", "--out", "tmp/run.json"]
    command = ["--", sys.executable, "-m", "pytest", "test_warning.py"]
    options = tmp_path / "warnings.args"
    if source == "nested-argfile":
        options.write_text("-W\nignore\n")
        (tmp_path / "pytest.args").write_text(f"@{options}\n")
        command.append(f"@{tmp_path / 'pytest.args'}")
    assert summary_main([*args, *command]) == 0
    out = vault / "tmp/run.json"
    passing = out.read_bytes()
    if source == "nested-argfile":
        options.write_text("-W\nerror\n")
    else:
        monkeypatch.setenv("PYTHONWARNINGS", "error")
    assert summary_main([*args, "--reuse-only", *command]) == 1
    assert out.read_bytes() == passing
    assert summary_main([*args, *command]) == 1
    assert json.loads(out.read_bytes())["counts"]["failed"] == 1


@pytest.mark.parametrize("source", ["ini", "environment", "override"])
def test_manifest_selects_the_executed_nodeids_with_configured_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    (tmp_path / "test_mode.py").write_text(
        "def pytest_generate_tests(metafunc):\n"
        "    if 'mode' in metafunc.fixturenames:\n"
        "        metafunc.parametrize('mode', [metafunc.config.pluginmanager.hasplugin('xdist')])\npytest_generate_tests.llmwiki_probe_safe = True\n"
        "def test_first(mode): assert not mode\ndef test_second(): pass\n"
    )
    common = ["--vault", str(tmp_path), "--collect-nodeids"]
    command = ["--", sys.executable, "-m", "pytest"]
    options = "-p no:xdist -k first --junitxml=result.xml --log-file=run.log --debug=debug.log -vv"
    if source == "ini":
        (tmp_path / "pytest.ini").write_text(f"[pytest]\naddopts = {options}\n")
    elif source == "environment":
        monkeypatch.setenv("PYTEST_ADDOPTS", options)
    else:
        command.extend(["-o", f"addopts={options}"])
    xml = tmp_path / "result.xml"
    xml.write_bytes(b"previous evidence")
    for log in ("run.log", "debug.log"):
        (tmp_path / log).write_bytes(b"previous log")
    cache_entry = tmp_path / ".pytest_cache/v/example"
    cache_entry.parent.mkdir(parents=True)
    cache_entry.write_bytes(b"previous cache")
    command.append("--cache-clear")
    manifest = "tmp/collection.json"
    assert summary_main([*common, "--collection-only", "--out", manifest, *command]) == 0
    collected = json.loads((tmp_path / manifest).read_bytes())
    assert collected["nodeids"] == ["test_mode.py::test_first[False]"]
    assert collected["selection_kind"] == "selector_subset"
    assert xml.read_bytes() == b"previous evidence"
    for log in ("run.log", "debug.log"):
        assert (tmp_path / log).read_bytes() == b"previous log"
    assert cache_entry.read_bytes() == b"previous cache"
    assert summary_main([*common, "--collection-manifest", manifest, "--out", "tmp/run.json", *command]) == 0
    report = json.loads((tmp_path / "tmp/run.json").read_bytes())
    assert report["counts"]["passed"] == 1
    assert report["source_tree_fingerprint"] == collected["source_tree_fingerprint"]
    assert report["toolchain_fingerprint"] == "unavailable"
    assert b'name="test_first[False]"' in xml.read_bytes()


def test_manifest_reuse_requires_the_collecting_toolchain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed_minimal_vault(tmp_path)
    test = tmp_path / "tests/test_env.py"
    test.parent.mkdir(exist_ok=True)
    test.write_text("def test_env(): pass\n", encoding="utf-8")
    command = ["--", sys.executable, "-m", "pytest", "tests/test_env.py"]
    args = ["--vault", str(tmp_path), "--collect-nodeids"]
    manifest = "tmp/collection.json"
    report = "tmp/report.json"
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", raising=False)
    assert summary_main([*args, "--out", report, *command]) == 0
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    assert summary_main([*args, "--collection-only", "--out", manifest, *command]) == 0
    monkeypatch.delenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD")
    use_manifest = [*args, "--collection-manifest", manifest, "--out", report]
    original = (tmp_path / report).read_bytes()
    assert summary_main([*use_manifest, "--reuse-only", *command]) == 1
    with pytest.raises(ValueError, match="collection pytest launcher fingerprint mismatch"):
        summary_main([*use_manifest, "--reuse-if-current", *command])
    assert (tmp_path / report).read_bytes() == original

    historical = json.loads((tmp_path / manifest).read_bytes())
    historical.pop("toolchain_fingerprint")
    (tmp_path / manifest).write_text(json.dumps(historical), encoding="utf-8")
    with pytest.raises(ValueError, match="regenerate the manifest"):
        summary_main([*use_manifest, *command])


def test_collection_only_rejects_launcher_drift_before_writing_manifest(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    target = tmp_path / "tmp/collection.json"
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(b"previous manifest")
    with (
        patch("ops.scripts.test.test_execution_summary._toolchain_fingerprint",
              side_effect=["a" * 16, "b" * 16]),
        patch("ops.scripts.test.test_execution_summary.collect_pytest_ids",
              return_value=(_result(returncode=0), CollectedInputs("", {}, ["tests/test_one.py::test_ok"]))),
        pytest.raises(ValueError, match="launcher changed during collection"),
    ):
        summary_main(["--vault", str(tmp_path), "--out", str(target), "--collection-only",
                      "--collect-nodeids", "--", sys.executable, "-m", "pytest"])
    assert target.read_bytes() == b"previous manifest"


@pytest.mark.parametrize("producer", ["main", "previous-pr"])
def test_old_fingerprints_require_fresh_execution(tmp_path: Path, producer: str) -> None:
    seed_minimal_vault(tmp_path)
    command = [sys.executable, "-m", "pytest"]
    report = build_report(tmp_path, command=command, suite="unit", duration_ms=1,
                          result=_result(returncode=0, stdout="1 passed"), context=_fixed_context())
    env = report["execution_environment"]
    versions = f"python={env['python_version']}|pytest={env['pytest_version']}"
    plugin = f"plugin_autoload_disabled={env['plugin_autoload_policy']['autoload_disabled']}"
    if producer == "main":
        fields = ("python_version", "pytest_version", "plugin_autoload_policy", "interpreter_path_class", "toolchain_contract")
        report["execution_environment"] = {key: env[key] for key in fields}
        env["plugin_autoload_policy"].pop("disable_autoload_option")
        legacy = f"{versions}|{plugin}"
    else:
        # The preceding writer omitted function bindings inside the collection file.
        legacy = (f"pytest-launcher-v40|optimize={env['python_optimize']}|{versions}|options={env['python_options_sha256']}"
                  f"|pytest_options={env['pytest_options_sha256']}|{plugin}"
                  f"|legacy_bracket_paths={env['junit_legacy_bracket_paths']}|junit_prefix={env['junit_prefix']}")
    report["toolchain_fingerprint"] = hashlib.sha256(legacy.encode()).hexdigest()[:16]
    diagnostics = reuse_currentness_diagnostics(
        report, vault=tmp_path, command=command, suite="unit",
        collect_nodeids=False, collect_nodeid_digest=None,
    )
    assert diagnostics["reason"] == REUSE_MISMATCH_INTERPRETER_TOOLCHAIN
    with pytest.raises(ValueError, match="launcher fingerprint"):
        build_reused_report(tmp_path, existing=report, command=command, suite="unit")
    path = tmp_path / "ops/reports/shard.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    aggregate = build_aggregate_report(tmp_path, shard_paths=["ops/reports/shard.json"], suite="unit")
    assert aggregate["status"] == "fail"


def test_reuse_validates_recorded_counts_instead_of_truncated_output(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    command = ["python", "-m", "pytest"]
    digest = {"status": "collected", "command": "python -m pytest --collect-only -q",
              "nodeid_count": 2, "sha256": "a" * 64, "reason": ""}
    existing = build_report(tmp_path, command=command, suite="full", duration_ms=1,
                            result=_result(returncode=0, stdout="2 passed"), collect_nodeid_digest=digest,
                            context=_fixed_context())
    existing["stdout_tail"] = "truncated diagnostic tail"
    reused = build_reused_report(tmp_path, existing=existing, command=command, suite="full", context=_fixed_context())
    assert reused["counts"]["passed"] == 2
    assert reused["nodeid_outcome_consistency"]["status"] == "pass"
    assert reused["status"] == "pass"
    assert reused["represents_full_suite"] is True


@pytest.mark.parametrize("option", ["--junit-xml", "--junitxml"])
@pytest.mark.parametrize("joined", [False, True], ids=["separate", "equals"])
@pytest.mark.parametrize("collect", [False, True], ids=["execution", "collection-manifest"])
def test_junit_output_alias_full_suite_evidence_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, joined: bool, collect: bool,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_sample.py").write_text(
        "def test_one():\n    assert True\n"
        "def test_two():\n    assert True\n",
        encoding="utf-8",
    )
    junit_path = "tmp/junit results.xml"
    manifest_path = "ops/reports/full.collection.json"
    report_path = "ops/reports/full.json"
    output_args = [f"{option}={junit_path}"] if joined else [option, junit_path]
    command = [sys.executable, "-m", "pytest", *output_args, "-q", "-p", "no:cacheprovider"]
    common = [
        "--vault", str(tmp_path), "--suite", "full-shard-1",
        "--timeout-seconds", "30", "--collect-timeout-seconds", "30",
    ]
    if collect:
        assert summary_main([
            *common, "--collect-nodeids", "--collection-only", "--out", manifest_path,
            "--", *command,
        ]) == 0
        manifest = json.loads((tmp_path / manifest_path).read_bytes())
        assert manifest["selection_kind"] == "full_suite"
        assert manifest["nodeid_count"] == 2
        assert manifest["semantic_command"] == "-m pytest -q -p no:cacheprovider"
        assert not (tmp_path / junit_path).exists()
    execution_args = [*common, "--out", report_path, "--junit-xml-path", junit_path]
    if collect:
        execution_args += ["--collect-nodeids", "--collection-manifest", manifest_path]
    assert summary_main([*execution_args, "--", *command]) == 0
    stored = tmp_path / report_path
    report = json.loads(stored.read_bytes())
    assert report["counts"]["passed"] == 2
    assert report["represents_full_suite"] is True
    assert [entry["path"] for entry in report["test_target_fingerprints"]] == ["tests/test_sample.py"]
    assert report["evidence_artifact_consistency"]["status"] == "pass"
    if collect:
        assert report["nodeid_outcome_consistency"]["status"] == "pass"
        assert summary_main([
            "--vault", str(tmp_path), "--validate-full-suite-sidecars", "--full-summary", report_path,
            "--full-collection-manifest", manifest_path, "--junit-xml-path", junit_path,
        ]) == 0
    aggregate = build_aggregate_report(
        tmp_path, shard_paths=[report_path], suite="full", context=_fixed_context(),
    )
    assert aggregate["status"] == "pass"
    assert aggregate["represents_full_suite"] is True
    original = stored.read_bytes()
    original_mtime = stored.stat().st_mtime_ns
    with patch("ops.scripts.test.test_execution_command_runtime.probe_collected_inputs", wraps=probe_collected_inputs) as collect:
        assert summary_main([*execution_args, "--reuse-only", "--", *command]) == 0
        collect.assert_called_once()
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime


def _reusable_existing_summary() -> dict[str, object]:
    return {
        "artifact_kind": "test_execution_summary",
        "status": "pass",
        "source_revision": "rev-current",
        "source_tree_fingerprint": "tree-current",
        "suite": "unit",
        "command": "python -m pytest tests/test_sample.py",
        "semantic_command": "-m pytest tests/test_sample.py",
        "toolchain_fingerprint": "toolchain-current",
        "test_target_fingerprints": [],
        "deselected_tests": [],
        "deselection_lifecycle": {"status": "pass"},
        "pytest_collect_nodeid_digest": {"status": "skipped"},
        "nodeid_outcome_consistency": {"status": "skipped"},
    }


def _current_reuse_state(**overrides: object) -> dict[str, object]:
    state: dict[str, object] = {
        "suite": "unit",
        "current_source_revision": "rev-current",
        "current_source_tree_fingerprint": "tree-current",
        "current_semantic_command": "-m pytest tests/test_sample.py",
        "current_toolchain_fingerprint": "toolchain-current",
        "current_display_command": "python -m pytest tests/test_sample.py",
        "current_target_fingerprints": [],
        "current_deselected_tests": [],
        "current_deselection_lifecycle": {"status": "pass"},
        "collect_nodeids": False,
        "collect_nodeid_digest": None,
    }
    state.update(overrides)
    return state


def _reuse_diagnostics(
    existing: dict[str, object],
    current_state: dict[str, object] | None = None,
) -> dict[str, Any]:
    state = _current_reuse_state() if current_state is None else current_state
    current_deselection_lifecycle = state["current_deselection_lifecycle"]
    current_target_fingerprints = state["current_target_fingerprints"]
    current_deselected_tests = state["current_deselected_tests"]
    collect_nodeid_digest = state["collect_nodeid_digest"]
    assert isinstance(current_deselection_lifecycle, dict)
    assert isinstance(current_target_fingerprints, list)
    assert isinstance(current_deselected_tests, list)
    assert collect_nodeid_digest is None or isinstance(collect_nodeid_digest, dict)
    return reuse_currentness_diagnostics_from_state(
        existing,
        suite=str(state["suite"]),
        current_source_revision=str(state["current_source_revision"]),
        current_source_tree_fingerprint=str(state["current_source_tree_fingerprint"]),
        current_semantic_command=str(state["current_semantic_command"]),
        current_toolchain_fingerprint=str(state["current_toolchain_fingerprint"]),
        current_display_command=str(state["current_display_command"]),
        current_target_fingerprints=cast(list[dict[str, Any]], current_target_fingerprints),
        current_deselected_tests=cast(list[dict[str, Any]], current_deselected_tests),
        current_deselection_lifecycle=cast(dict[str, Any], current_deselection_lifecycle),
        collect_nodeids=bool(state["collect_nodeids"]),
        collect_nodeid_digest=cast(dict[str, Any] | None, collect_nodeid_digest),
    )


@given(
    reason=st.sampled_from(
        [
            REUSE_MISMATCH_MISSING_SUMMARY,
            REUSE_MISMATCH_SOURCE_REVISION,
            REUSE_MISMATCH_SOURCE_TREE,
            REUSE_MISMATCH_COMMAND_IDENTITY,
            REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
        ]
    )
)
def test_property_6_reuse_diagnostics_select_exactly_one_mismatch_code(reason: str) -> None:
    """Feature: release-evidence-sync, Property 6: reuse diagnostics select exactly one mismatch code"""
    existing = _reusable_existing_summary()
    if reason == REUSE_MISMATCH_MISSING_SUMMARY:
        existing = {}
    elif reason == REUSE_MISMATCH_SOURCE_REVISION:
        existing["source_revision"] = "rev-observed"
    elif reason == REUSE_MISMATCH_SOURCE_TREE:
        existing["source_tree_fingerprint"] = "tree-observed"
    elif reason == REUSE_MISMATCH_COMMAND_IDENTITY:
        existing["semantic_command"] = "-m pytest tests/test_other.py"
    elif reason == REUSE_MISMATCH_INTERPRETER_TOOLCHAIN:
        existing["toolchain_fingerprint"] = "toolchain-observed"

    diagnostics = _reuse_diagnostics(existing)

    assert diagnostics["reusable"] is False
    assert diagnostics["reason"] == reason
    assert diagnostics["executable_path_differs_only"] is False
    if reason == REUSE_MISMATCH_SOURCE_REVISION:
        assert diagnostics["current_source_revision"] == "rev-current"
        assert diagnostics["observed_source_revision"] == "rev-observed"
        assert diagnostics["result_reusable"] is True
    if reason == REUSE_MISMATCH_SOURCE_TREE:
        assert diagnostics["current_source_tree_fingerprint"] == "tree-current"
        assert diagnostics["observed_source_tree_fingerprint"] == "tree-observed"


@given(component=st.sampled_from(["path_only", "source_tree", "command", "toolchain"]))
def test_property_7_executable_path_only_differences_never_fail_reuse(component: str) -> None:
    """Feature: release-evidence-sync, Property 7: executable-path-only differences never fail reuse"""
    existing = _reusable_existing_summary()
    current_state = _current_reuse_state()
    if component == "path_only":
        existing["command"] = "/old/venv/bin/python -m pytest tests/test_sample.py"
        current_state["current_display_command"] = "/new/venv/bin/python -m pytest tests/test_sample.py"
    elif component == "source_tree":
        existing["source_tree_fingerprint"] = "tree-observed"
    elif component == "command":
        existing["semantic_command"] = "-m pytest tests/test_other.py"
    elif component == "toolchain":
        existing["toolchain_fingerprint"] = "toolchain-observed"

    diagnostics = _reuse_diagnostics(existing, current_state)

    if component == "path_only":
        assert diagnostics["reusable"] is True
        assert diagnostics["reason"] is None
        assert diagnostics["executable_path_differs_only"] is True
    elif component == "source_tree":
        assert diagnostics["reason"] == REUSE_MISMATCH_SOURCE_TREE
    elif component == "command":
        assert diagnostics["reason"] == REUSE_MISMATCH_COMMAND_IDENTITY
    elif component == "toolchain":
        assert diagnostics["reason"] == REUSE_MISMATCH_INTERPRETER_TOOLCHAIN


@pytest.mark.parametrize(
    ("changes", "expected_reason"),
    [
        (None, REUSE_MISMATCH_MISSING_SUMMARY),
        ({"source_revision": "old-rev"}, REUSE_MISMATCH_SOURCE_REVISION),
        ({"source_tree_fingerprint": "old-tree"}, REUSE_MISMATCH_SOURCE_TREE),
        ({"semantic_command": "-m pytest tests/test_other.py"}, REUSE_MISMATCH_COMMAND_IDENTITY),
        ({"toolchain_fingerprint": "old-toolchain"}, REUSE_MISMATCH_INTERPRETER_TOOLCHAIN),
    ],
)
def test_reuse_diagnostics_reports_each_mismatch_code(
    changes: dict[str, str] | None, expected_reason: str
) -> None:
    existing = {**_reusable_existing_summary(), **changes} if changes is not None else {}

    diagnostics = _reuse_diagnostics(existing)

    assert diagnostics["reusable"] is False
    assert diagnostics["reason"] == expected_reason


@pytest.mark.parametrize("transition", ["create", "edit", "remove", "directory", "permission"])
@pytest.mark.parametrize("custom_shard", [False, True], ids=["default-shard", "custom-shard"])
@pytest.mark.parametrize("collection_policy", [None, "default", "custom"])
def test_composed_summary_preserves_shard_overlay_dependency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str, custom_shard: bool,
    collection_policy: str | None,
) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests/test_sample.py").write_text("def test_ok(): pass\n")
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    if transition in {"edit", "remove"}:
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    command = [sys.executable, "-m", "pytest"]
    shard = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"),
        policy_path=custom if custom_shard else None, context=_fixed_context(),
    )
    manifest_path = "ops/reports/policy-collection.json"
    digest = collect_pytest_nodeid_digest(
        tmp_path, command, timeout_seconds=30, collection_manifest_out=manifest_path, suite="unit",
        deselection_lifecycle=shard["deselection_lifecycle"],
        policy_path=custom if collection_policy == "custom" or (collection_policy is None and custom_shard) else None,
        context=_fixed_context(),
    )
    assert collection_manifest_reference_is_current(tmp_path, digest)
    assert collection_manifest_reference_is_rebindable(tmp_path, digest)

    if collection_policy is not None:
        shard = build_report(
            tmp_path, command=command, suite="unit", duration_ms=1,
            result=_result(returncode=0, stdout="1 passed in 0.01s"),
            policy_path=custom if custom_shard else None, context=_fixed_context(),
            collect_nodeids=True, collect_nodeid_digest=digest,
        )
    independent = custom_shard and collection_policy != "default"
    collection_independent = collection_policy == "custom" or (collection_policy is None and custom_shard)
    paths = ["ops/reports/policy-shard.json"]
    (tmp_path / paths[0]).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / paths[0]).write_text(json.dumps(shard), encoding="utf-8")
    control_path = "ops/reports/independent-shard.json"
    control = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"),
        policy_path=custom, context=_fixed_context(),
    )
    (tmp_path / control_path).write_text(json.dumps(control), encoding="utf-8")
    # Multiple shards drop the single-manifest reference; the dependency must
    # still survive both that composition and a subsequent custom aggregate.
    for name in ("aggregate", "mixed", "nested"):
        report = build_aggregate_report(
            tmp_path, shard_paths=[paths[-1], *([control_path] if name == "mixed" else [])], suite="unit",
            policy_path=custom, context=_fixed_context(),
        )
        path = f"ops/reports/policy-{name}.json"
        (tmp_path / path).write_text(json.dumps(report), encoding="utf-8")
        assert report["status"] == "pass"
        assert reusable_aggregate_summary_diagnostics(tmp_path, path, suite="unit")["reusable"]
        paths.append(path)
    reused = build_reused_report(
        tmp_path, existing=shard, command=command, suite="unit",
        policy_path=custom, context=_fixed_context(),
        collect_nodeids=collection_policy is not None,
        collect_nodeid_digest=digest if collection_policy is not None else None,
    )
    reused_path = "ops/reports/policy-reused.json"
    (tmp_path / reused_path).write_text(json.dumps(reused), encoding="utf-8")

    if transition == "remove":
        local.unlink()
    elif transition == "directory":
        local.mkdir()
    elif transition == "permission":
        # Model an inaccessible parent without depending on the runner's UID.
        # Path.exists() also hides this stat failure on supported Python 3.14.
        original_stat = Path.stat
        original_read_bytes = Path.read_bytes

        def denied_stat(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path == local:
                raise PermissionError("synthetic overlay access denied")
            return original_stat(path, follow_symlinks=follow_symlinks)

        def denied_read_bytes(path: Path) -> bytes:
            if path == local:
                raise PermissionError("synthetic overlay access denied")
            return original_read_bytes(path)

        monkeypatch.setattr(Path, "stat", denied_stat)
        monkeypatch.setattr(Path, "read_bytes", denied_read_bytes)
    else:
        local.write_text("schema_version: 1\noverrides: {}\n# changed\n", encoding="utf-8")
    for path in paths[1:]:
        out_path = tmp_path / "ops/reports/reuse-only-output.json"
        assert summary_main([
            "--vault", str(tmp_path), "--aggregate", "--suite", "unit",
            "--reuse-only", "--reuse-from", path, "--out", str(out_path),
        ]) == (0 if independent else 1)
        assert not out_path.exists()
        diagnostics = reusable_aggregate_summary_diagnostics(tmp_path, path, suite="unit")
        assert diagnostics["reusable"] is independent
        assert diagnostics["result_reusable"] is independent
    assert reuse_currentness_diagnostics(
        reused, vault=tmp_path, command=command, suite="unit",
        collect_nodeids=collection_policy is not None,
        collect_nodeid_digest=digest if collection_policy is not None else None,
    )["reusable"] is independent
    assert collection_manifest_reference_is_current(tmp_path, digest) is collection_independent
    assert collection_manifest_reference_is_rebindable(tmp_path, digest) is collection_independent
    if not collection_independent:
        with pytest.raises(ValueError, match="local corpus policy drift"):
            load_collection_manifest_digest(
                tmp_path, manifest_path, expected_suite="unit", expected_semantic_command="-m pytest"
            )
    freshness = build_freshness_report(
        tmp_path, policy_path=custom, context=_fixed_context(), mtime_source="embedded_currentness"
    )
    records = {row["path"]: row for row in freshness["artifact_records"]}
    for path in [*paths, reused_path]:
        assert records[path]["schema_validation_status"] == "pass"
        assert records[path]["source_tree_fingerprint_status"] == "current"
        assert records[path]["currentness_status"] == ("current" if independent else "stale")
    rebuilt = build_aggregate_report(
        tmp_path, shard_paths=[paths[0]], suite="unit", policy_path=custom, context=_fixed_context()
    )
    assert rebuilt["status"] == ("pass" if independent else "fail")


@pytest.mark.parametrize("transition", ["create", "edit", "remove"])
@pytest.mark.parametrize("collection_mode", ["default", "custom", "inline"])
def test_cross_policy_collection_cli_reuse_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    transition: str, collection_mode: str,
) -> None:
    """Exercise real pytest collection/execution, persisted evidence and cache-only CLI."""
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    if transition != "create":
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    test_path = tmp_path / "tests/test_policy_flow.py"
    test_path.parent.mkdir(exist_ok=True)
    test_path.write_text(
        "from pathlib import Path\n"
        "def test_ok():\n"
        "    counter = Path('tmp/executions.txt')\n"
        "    counter.parent.mkdir(exist_ok=True)\n"
        "    counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_policy_flow.py"]
    manifest_path = "ops/reports/native-collection.json"
    summary_path = "ops/reports/native-summary.json"
    common = ["--vault", str(tmp_path), "--suite", "unit", "--collect-nodeids"]
    collection_args = [*common, "--collection-only", "--out", manifest_path]
    independent = collection_mode != "default"
    if collection_mode == "custom":
        collection_args += ["--policy", custom]
    execution_args = [*common, "--policy", custom, "--out", summary_path]
    if collection_mode != "inline":
        execution_args += ["--collection-manifest", manifest_path]
        assert summary_main([*collection_args, "--", *command]) == 0
    assert summary_main([*execution_args, "--", *command]) == 0
    stored = tmp_path / summary_path
    original = stored.read_bytes()
    original_mtime = stored.stat().st_mtime_ns
    assert summary_main([*execution_args, "--reuse-only", "--", *command]) == 0

    if transition == "remove":
        local.unlink()
    else:
        local.write_text("schema_version: 1\noverrides: {}\n# updated\n", encoding="utf-8")
    assert summary_main([*execution_args, "--reuse-only", "--", *command]) == (0 if independent else 1)
    assert stored.read_bytes() == original
    assert stored.stat().st_mtime_ns == original_mtime
    assert (tmp_path / "tmp/executions.txt").read_text() == "1"
    # Refresh the actual collection input, then let the normal fallback run.
    if collection_mode != "inline":
        assert summary_main([*collection_args, "--", *command]) == 0
    assert summary_main([*execution_args, "--reuse-if-current", "--", *command]) == 0
    assert (tmp_path / "tmp/executions.txt").read_text() == ("1" if independent else "2")
    assert summary_main([*execution_args, "--reuse-only", "--", *command]) == 0


@pytest.mark.parametrize("write_manifest", [False, True])
def test_collection_preserves_its_original_policy_snapshot(tmp_path: Path, write_manifest: bool) -> None:
    seed_minimal_vault(tmp_path)
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    command = [sys.executable, "-m", "pytest"]

    from ops.scripts.test.test_execution_command_runtime import collect_pytest_ids

    (tmp_path / "test_sample.py").write_text("def test_ok(): pass\n")

    def collect_with_policy_change(*args: Any, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs | None]:
        result = collect_pytest_ids(*args, **kwargs)
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
        return result

    output = "ops/reports/changing-collection.json"
    with patch("ops.scripts.test.test_execution_summary.collect_pytest_ids", side_effect=collect_with_policy_change):
        if write_manifest:
            with pytest.raises(ValueError, match="policy changed during collection"):
                collect_pytest_nodeid_digest(
                    tmp_path, command, timeout_seconds=30,
                    collection_manifest_out=output, context=_fixed_context(),
                )
            assert not (tmp_path / output).exists()
        else:
            digest = collect_pytest_nodeid_digest(tmp_path, command, timeout_seconds=30)
            assert digest["local_corpus_policy"] == "missing"
            with pytest.raises(ValueError, match="local corpus policy drift"):
                build_report(
                    tmp_path, command=command, suite="unit", duration_ms=1,
                    result=_result(returncode=0, stdout="1 passed in 0.01s"),
                    collect_nodeids=True, collect_nodeid_digest=digest, context=_fixed_context(),
                )


@pytest.mark.parametrize("transition", ["create", "edit", "remove"])
@pytest.mark.parametrize("mode", ["direct", "inline", "inherited", "independent"])
def test_cli_rejects_policy_changes_during_real_test_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transition: str, mode: str,
) -> None:
    seed_minimal_vault(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    local_path = "ops/policies/wiki-maintainer-policy.local.yaml"
    before = None if transition == "create" else "schema_version: 1\noverrides: {}\n"
    if before is not None:
        (tmp_path / local_path).write_text(before, encoding="utf-8")
    observed_path = custom if mode == "independent" else local_path
    observed_file = tmp_path / observed_path
    expected = hashlib.sha256(observed_file.read_bytes()).hexdigest() if observed_file.exists() else None
    update = (
        "local.unlink()" if transition == "remove" else
        "local.write_text('schema_version: 1\\noverrides: {}\\n# changed during execution\\n', encoding='utf-8')"
    )
    test_file = tmp_path / "tests/test_policy_during_execution.py"
    test_file.parent.mkdir(exist_ok=True)
    test_file.write_text(
        "import hashlib\n"
        "from pathlib import Path\n"
        "def test_consumes_policy_before_it_changes():\n"
        f"    local = Path({local_path!r})\n"
        f"    policy_input = Path({observed_path!r})\n"
        "    observed = hashlib.sha256(policy_input.read_bytes()).hexdigest() if policy_input.exists() else None\n"
        f"    assert observed == {expected!r}\n"
        "    counter = Path('tmp/executions.txt')\n"
        "    counter.parent.mkdir(exist_ok=True)\n"
        "    counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')\n"
        "    if Path('tmp/change-policy').exists():\n"
        f"        {update}\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test_file.relative_to(tmp_path))]
    out_path = "ops/reports/during-execution.json"
    args = ["--vault", str(tmp_path), "--suite", "unit", "--timeout-seconds", "30", "--out", out_path]
    if mode in {"inherited", "independent"}:
        args += ["--policy", custom]
    if mode in {"inline", "inherited"}:
        args += ["--collect-nodeids"]
    if mode == "inherited":
        manifest_path = "ops/reports/during-execution-collection.json"
        assert summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--collect-nodeids",
            "--collection-only", "--out", manifest_path, "--", *command,
        ]) == 0
        args += ["--collection-manifest", manifest_path]
    assert summary_main([*args, "--", *command]) == 0
    stored = tmp_path / out_path
    original, original_mtime = stored.read_bytes(), stored.stat().st_mtime_ns
    (tmp_path / "tmp/change-policy").touch()
    if mode == "independent":
        assert summary_main([*args, "--", *command]) == 0
    else:
        with pytest.raises(ValueError, match="policy.*(changed|drift)"):
            summary_main([*args, "--", *command])
        assert stored.read_bytes() == original
        assert stored.stat().st_mtime_ns == original_mtime
    assert (tmp_path / "tmp/executions.txt").read_text() == "2"
    assert summary_main([*args, "--reuse-only", "--", *command]) == (0 if mode == "independent" else 1)
    assert (tmp_path / "tmp/executions.txt").read_text() == "2"


@pytest.mark.parametrize("composition", ["direct", "collection", "aggregate", "reused", "derived"])
def test_legacy_custom_evidence_requires_known_composed_dependencies(
    tmp_path: Path, composition: str,
) -> None:
    seed_minimal_vault(tmp_path)
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    report = build_report(
        tmp_path, command=[sys.executable, "-m", "pytest"], suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"),
        policy_path=custom, context=_fixed_context(),
    )
    # These are the fields an older writer emitted without transitive binding.
    report["input_fingerprints"].pop("local_corpus_policy", None)
    if composition == "collection":
        manifest = build_collection_manifest(
            tmp_path, suite="unit", semantic_command="-m pytest",
            nodeids=["tests/test_sample.py::test_ok"], selection_kind="selector_subset",
            toolchain_fingerprint=report["toolchain_fingerprint"],
            deselected_tests=[], deselection_lifecycle=report["deselection_lifecycle"],
            context=_fixed_context(),
        )
        path = "ops/reports/old-collection.json"
        write_collection_manifest(tmp_path, manifest, path)
        digest = load_collection_manifest_digest(
            tmp_path, path, expected_suite="unit", expected_semantic_command="-m pytest",
        )
        digest.pop("local_corpus_policy", None)
        report["pytest_collect_nodeid_digest"] = digest
    elif composition != "direct":
        report["summary_mode"] = composition
    for legacy_scope in (False, True):
        if legacy_scope:
            report["input_fingerprints"].pop("custom_policy_path", None)
        assert local_corpus_policy_is_current(tmp_path, report) is (composition == "direct")
        path = "ops/reports/legacy-policy-summary.json"
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(json.dumps(report), encoding="utf-8")
        aggregate = build_aggregate_report(
            tmp_path, shard_paths=[path], suite="unit", policy_path=custom, context=_fixed_context(),
        )
        assert aggregate["status"] == ("pass" if composition == "direct" else "fail")
        assert local_corpus_policy_is_current(tmp_path, aggregate) is (composition == "direct")


@pytest.mark.parametrize("outcome", ["pass", "fail", "timeout", "interrupted"])
@pytest.mark.parametrize("change", ["unchanged", "overlay", "base", "custom"])
def test_execution_policy_guard_covers_every_completion_path(
    tmp_path: Path, outcome: str, change: str,
) -> None:
    seed_minimal_vault(tmp_path)
    custom = "ops/policies/custom-policy.yaml"
    base = tmp_path / "ops/policies/wiki-maintainer-policy.yaml"
    (tmp_path / custom).write_bytes(base.read_bytes())
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    policy_path = custom if change == "custom" else None
    command = [sys.executable, "-m", "pytest"]
    prior = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"),
        policy_path=policy_path, context=_fixed_context(),
    )
    output = tmp_path / "ops/reports/completion-summary.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    original = json.dumps(prior).encode()
    output.write_bytes(original)

    def complete(*args: Any, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs | None]:
        if change != "unchanged":
            changed_path = {"overlay": local, "base": base, "custom": tmp_path / custom}[change]
            changed_path.write_bytes(changed_path.read_bytes() + b"\n# changed during execution\n")
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome == "pass":
            return _passing_execution(command, cwd=tmp_path, stdout="1 passed in 0.01s")
        return _result(
            returncode=1,
            stdout="1 failed in 0.01s",
            timed_out=outcome == "timeout",
            termination_reason="timeout" if outcome == "timeout" else "completed",
        ), None

    args = ["--vault", str(tmp_path), "--suite", "unit", "--out", str(output)]
    if policy_path:
        args += ["--policy", policy_path]
    with patch("ops.scripts.test.test_execution_summary.execute_test_command", side_effect=complete):
        if change != "unchanged":
            with pytest.raises(ValueError, match="policy changed during test execution"):
                summary_main([*args, "--", *command])
            assert output.read_bytes() == original
        else:
            expected_code = 130 if outcome == "interrupted" else (0 if outcome == "pass" else 1)
            assert summary_main([*args, "--", *command]) == expected_code
            report = json.loads(output.read_text())
            assert report["status"] == outcome
            assert report["input_fingerprints"]["policy"] == prior["input_fingerprints"]["policy"]
            assert report["input_fingerprints"]["local_corpus_policy"] == prior["input_fingerprints"]["local_corpus_policy"]


def test_changed_collection_policy_blocks_command_start(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    output = tmp_path / "ops/reports/blocked-summary.json"

    def collect_with_changed_policy(*args: Any, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs]:
        (tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml").write_text(
            "schema_version: 1\noverrides: {}\n", encoding="utf-8",
        )
        return _result(returncode=0), CollectedInputs("", {}, ["tests/test_sample.py::test_ok"])

    with patch("ops.scripts.test.test_execution_summary.collect_pytest_ids", side_effect=collect_with_changed_policy) as run:
        with pytest.raises(ValueError, match="local corpus policy drift"):
            summary_main([
                "--vault", str(tmp_path), "--suite", "unit", "--collect-nodeids",
                "--out", str(output), "--", sys.executable, "-m", "pytest",
            ])
        assert run.call_count == 1  # Collection ran; the test command never started.
        assert "--collect-only" in run.call_args.args[1]
    assert not output.exists()


@pytest.mark.parametrize("unreadable", ["directory", "permission"])
def test_inherited_policy_read_failure_after_execution_preserves_cached_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str,
) -> None:
    seed_minimal_vault(tmp_path)
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests/test_sample.py").write_text("def test_ok(): pass\n")
    custom = "ops/policies/custom-policy.yaml"
    (tmp_path / custom).write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    command = [sys.executable, "-m", "pytest"]
    bootstrap = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"), context=_fixed_context(),
    )
    manifest_path = "ops/reports/unreadable-collection.json"
    collect_pytest_nodeid_digest(
        tmp_path, command, timeout_seconds=30, collection_manifest_out=manifest_path, suite="unit",
        deselection_lifecycle=bootstrap["deselection_lifecycle"], context=_fixed_context(),
    )
    output = tmp_path / "ops/reports/unreadable-summary.json"
    original = json.dumps(bootstrap).encode()
    output.write_bytes(original)
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    original_read = Path.read_bytes

    def deny_local(path: Path) -> bytes:
        if path == local:
            raise PermissionError("synthetic inaccessible overlay")
        return original_read(path)

    def complete(*args: Any, **kwargs: Any) -> tuple[TimedProcessResult, None]:
        if unreadable == "directory":
            local.mkdir()
        else:
            monkeypatch.setattr(Path, "read_bytes", deny_local)
        return _result(returncode=0, stdout="1 passed in 0.01s"), None

    with (
        patch("ops.scripts.test.test_execution_summary.execute_test_command", side_effect=complete),
        pytest.raises(ValueError, match="policy changed during test execution"),
    ):
        summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--policy", custom,
            "--collect-nodeids", "--collection-manifest", manifest_path,
            "--out", str(output), "--", *command,
        ])
    assert output.read_bytes() == original


@pytest.mark.parametrize("initial_overlay", [False, True])
def test_composition_rejects_conflicting_policy_snapshots(tmp_path: Path, initial_overlay: bool) -> None:
    seed_minimal_vault(tmp_path)
    local = tmp_path / "ops/policies/wiki-maintainer-policy.local.yaml"
    if initial_overlay:
        local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
    command = [sys.executable, "-m", "pytest"]
    kwargs = {
        "command": command, "suite": "unit", "duration_ms": 1,
        "result": _result(returncode=0, stdout="1 passed in 0.01s"), "context": _fixed_context(),
    }
    before = build_report(tmp_path, **kwargs)
    manifest = build_collection_manifest(
        tmp_path, suite="unit", semantic_command="-m pytest",
        nodeids=["tests/test_sample.py::test_ok"], selection_kind="selector_subset",
        toolchain_fingerprint=before["toolchain_fingerprint"],
        deselected_tests=[], deselection_lifecycle=before["deselection_lifecycle"], context=_fixed_context(),
    )
    path = "ops/reports/snapshot-collection.json"
    write_collection_manifest(tmp_path, manifest, path)
    digest = load_collection_manifest_digest(tmp_path, path, expected_suite="unit", expected_semantic_command="-m pytest")
    local.write_text("schema_version: 1\noverrides: {}\n# different snapshot\n", encoding="utf-8")
    with pytest.raises(ValueError, match="local corpus policy drift"):
        build_report(tmp_path, **kwargs, collect_nodeids=True, collect_nodeid_digest=digest)
    with pytest.raises(ValueError, match="local corpus policy drift"):
        build_reused_report(tmp_path, existing=before, command=command, suite="unit", context=_fixed_context())
    after = build_report(tmp_path, **kwargs)
    paths = ["ops/reports/before.json", "ops/reports/after.json"]
    for path, report in zip(paths, (before, after), strict=True):
        (tmp_path / path).write_text(json.dumps(report), encoding="utf-8")
    aggregate = build_aggregate_report(tmp_path, shard_paths=paths, suite="unit", context=_fixed_context())
    assert aggregate["status"] == "fail"
    assert not local_corpus_policy_is_current(tmp_path, aggregate)
    assert aggregate["input_fingerprints"]["local_corpus_policy"] != after["input_fingerprints"]["local_corpus_policy"]


@pytest.mark.parametrize("relocation", ["delete", "move", "invalid-yaml", "invalid-schema"])
@pytest.mark.parametrize("mode", ["rerun", "reuse-only", "rebind-only"])
def test_unavailable_cached_policy_falls_back_without_bypassing_reuse_only(
    tmp_path: Path, relocation: str, mode: str
) -> None:
    seed_minimal_vault(tmp_path)
    custom = tmp_path / "custom-policy.yaml"
    custom.write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    command = [sys.executable, "-m", "pytest"]
    existing = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="1 passed in 0.01s"),
        policy_path="custom-policy.yaml", context=_fixed_context(),
    )
    cache_path = tmp_path / "ops/reports/cached-summary.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_bytes = json.dumps(existing).encode()
    cache_path.write_bytes(cache_bytes)
    if relocation == "delete":
        custom.unlink()
    elif relocation == "move":
        custom.rename(tmp_path / "moved-policy.yaml")
    elif relocation == "invalid-yaml":
        custom.write_text("invalid: [", encoding="utf-8")
    else:
        custom.write_text("{}\n", encoding="utf-8")
    flags = ["--reuse-if-current"]
    if mode != "rerun":
        flags.append("--reuse-only")
    if mode == "rebind-only":
        flags.append("--refresh-revision-if-same-tree")
    out_path = tmp_path / "ops/reports/refreshed-summary.json"
    with patch(
        "ops.scripts.test.test_execution_summary.execute_test_command",
        side_effect=partial(_passing_execution, stdout="2 passed in 0.01s"),
    ) as run:
        result = summary_main([
            "--vault", str(tmp_path), "--out", str(out_path), "--suite", "unit",
            "--reuse-from", str(cache_path), *flags, "--", *command,
        ])
    assert cache_path.read_bytes() == cache_bytes
    assert result == (0 if mode == "rerun" else 1)
    assert run.call_count == (1 if mode == "rerun" else 0)
    if mode == "rerun":
        refreshed = json.loads(out_path.read_text(encoding="utf-8"))
        assert refreshed["counts"]["passed"] == 2
        assert refreshed["policy"]["path"] == "ops/policies/wiki-maintainer-policy.yaml"
        assert refreshed.get("summary_mode") != "reused"
    else:
        assert not out_path.exists()


def test_removed_cache_policy_runs_real_pytest_with_current_default_policy(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    custom = tmp_path / "custom-policy.yaml"
    custom.write_bytes((tmp_path / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
    test_file = tmp_path / "tests/test_sample.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    test_file.write_text(
        "from pathlib import Path\ndef test_ok():\n    Path('tmp/executed').write_text('yes')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "tests/test_sample.py", "-p", "no:cacheprovider"]
    existing = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1,
        result=_result(returncode=0, stdout="2 passed in 0.01s"),
        policy_path="custom-policy.yaml", context=_fixed_context(),
    )
    out_path = tmp_path / "ops/reports/test-execution-summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(existing), encoding="utf-8")
    custom.unlink()

    assert summary_main([
        "--vault", str(tmp_path), "--out", str(out_path), "--suite", "unit",
        "--reuse-if-current", "--timeout-seconds", "30", "--", *command,
    ]) == 0
    assert (tmp_path / "tmp/executed").read_text(encoding="utf-8") == "yes"
    refreshed = json.loads(out_path.read_text(encoding="utf-8"))
    assert refreshed["counts"]["passed"] == 1
    assert refreshed["policy"]["path"] == "ops/policies/wiki-maintainer-policy.yaml"
    assert refreshed.get("summary_mode") != "reused"


@pytest.fixture(autouse=True)
def python_for_test_commands(monkeypatch):
    # Fixtures launching "python" need the interpreter with the test dependencies.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])


class TestExecutionSummaryTest(unittest.TestCase):
    def test_parse_pytest_counts_reads_terminal_summary(self) -> None:
        counts = parse_pytest_counts(
            "= 4 failed, 12 passed, 2 skipped, 1548 subtests passed, 1 warning in 0.50s ="
        )

        self.assertEqual(counts["passed"], 12)
        self.assertEqual(counts["failed"], 4)
        self.assertEqual(counts["skipped"], 2)
        self.assertEqual(counts["subtests_passed"], 1548)
        self.assertEqual(counts["warnings"], 1)

    def test_classify_status_distinguishes_release_relevant_outcomes(self) -> None:
        self.assertEqual(classify_status(_result(returncode=0), parse_pytest_counts("2 passed")), "pass")
        self.assertEqual(
            classify_status(_result(returncode=1), parse_pytest_counts("1 failed")),
            "fail",
        )
        self.assertEqual(
            classify_status(_result(returncode=1), parse_pytest_counts("1 failed, 3 passed")),
            "partial-pass",
        )
        self.assertEqual(
            classify_status(_result(returncode=1, timed_out=True), parse_pytest_counts("3 passed")),
            "timeout",
        )
        self.assertEqual(
            classify_status(_result(returncode=130), parse_pytest_counts("")),
            "interrupted",
        )

    def test_main_emits_opt_in_command_heartbeat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            def fake_run_with_timeout(command: list[str], **_kwargs: object) -> tuple[TimedProcessResult, CollectedInputs]:
                heartbeat_callback = cast(
                    Callable[[CommandHeartbeat], None] | None,
                    _kwargs.get("heartbeat_callback"),
                )
                self.assertEqual(_kwargs.get("heartbeat_interval_seconds"), 1)
                self.assertIsNotNone(heartbeat_callback)
                heartbeat_callback(
                    CommandHeartbeat(
                        args=["python", "-m", "pytest"],
                        heartbeat_index=1,
                        elapsed_seconds=12.25,
                        timeout_seconds=30,
                        quiet_seconds=12,
                    )
                )
                return _passing_execution(command, cwd=vault, stdout="= 1 passed in 0.01s =")

            stderr = io.StringIO()
            stdout = io.StringIO()
            with (
                patch(
                    "ops.scripts.test.test_execution_summary.execute_test_command",
                    side_effect=fake_run_with_timeout,
                ),
                redirect_stderr(stderr),
                redirect_stdout(stdout),
            ):
                status = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "tmp/test-summary.json",
                        "--suite",
                        "unit",
                        "--timeout-seconds",
                        "30",
                        "--heartbeat-interval-seconds",
                        "1",
                        "--heartbeat-label",
                        "unit-shard-1",
                        "--execution-log-out",
                        "build/test-summary.log",
                        "--",
                        sys.executable,
                        "-m",
                        "pytest",
                    ]
                )

            self.assertEqual(status, 0)
            heartbeat = stderr.getvalue()
            self.assertIn("test-execution-summary-heartbeat", heartbeat)
            self.assertIn("suite=unit", heartbeat)
            self.assertIn("shard=unit-shard-1", heartbeat)
            self.assertIn("elapsed_seconds=12.2", heartbeat)
            self.assertIn("quiet_seconds=12", heartbeat)
            self.assertIn("log=build/test-summary.log", heartbeat)

    def test_build_report_validates_schema_and_preserves_partial_pass(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text(
                "def test_ok():\n    assert True\n",
                encoding="utf-8",
            )

            report = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_sample.py::test_ok"],
                result=_result(returncode=1, stdout="= 1 failed, 2 passed in 1.00s ="),
                duration_ms=1234,
                suite="unit",
                context=_fixed_context(),
            )
            schema = load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)

            self.assertEqual(validate_with_schema(report, schema), [])
            self.assertEqual(report["artifact_kind"], "test_execution_summary")
            self.assertEqual(report["$schema"], TEST_EXECUTION_SUMMARY_SCHEMA_PATH)
            self.assertEqual(report["generated_at"], "2026-04-29T00:00:00Z")
            self.assertEqual(report["suite_scope"], "fast_unit")
            self.assertFalse(report["represents_full_suite"])
            self.assertIn("pytest selectors", report["not_full_suite_reason"])
            self.assertEqual(report["full_suite_evidence"]["status"], "not_represented")
            self.assertEqual(report["full_suite_evidence"]["release_builder_environment"], ".venv clean release-builder")
            self.assertEqual(report["status"], "partial-pass")
            self.assertEqual(report["counts"]["passed"], 2)
            self.assertEqual(report["counts"]["failed"], 1)
            self.assertRegex(report["execution_environment"]["python_version"], r"^\d+\.\d+\.\d+")
            self.assertRegex(report["execution_environment"]["pytest_version"], r"^(unavailable|\d+\.\d+)")
            self.assertEqual(
                report["execution_environment"]["plugin_autoload_policy"]["env_var"],
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
            )
            self.assertIn(
                report["execution_environment"]["interpreter_path_class"],
                {"path_lookup", "external_absolute"},
            )
            self.assertEqual(report["execution_environment"]["toolchain_contract"]["status"], "pass")
            self.assertEqual(
                report["execution_environment"]["toolchain_contract"]["release_evidence_effect"],
                "eligible",
            )
            self.assertEqual(
                report["test_target_fingerprints"],
                [
                    {
                        "path": "tests/test_sample.py",
                        "sha256": hashlib.sha256(test_file.read_bytes()).hexdigest(),
                    }
                ],
            )
            self.assertIn("test_targets", report["input_fingerprints"])
            self.assertEqual(report["deselected_tests"], [])
            self.assertEqual(report["pytest_collect_nodeid_digest"]["status"], "skipped")
            self.assertEqual(report["nodeid_outcome_consistency"]["status"], "skipped")
            self.assertEqual(report["evidence_artifacts"], [])

    def test_build_report_marks_selector_free_pytest_as_full_suite_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            report = build_report(
                vault,
                command=["python", "-m", "pytest"],
                result=_result(returncode=0, stdout="= 7 passed in 1.00s ="),
                duration_ms=1234,
                suite="pytest",
                context=_fixed_context(),
            )

            self.assertEqual(report["suite_scope"], "full_suite")
            self.assertTrue(report["represents_full_suite"])
            self.assertEqual(report["not_full_suite_reason"], "")
            self.assertEqual(report["full_suite_evidence"]["status"], "represented")
            self.assertEqual(
                report["full_suite_evidence"]["required_command"],
                "make test-execution-summary-full-current-or-refresh",
            )
            self.assertEqual(report["full_suite_evidence"]["raw_pytest_command"], "python -m pytest")
            self.assertEqual(report["full_suite_evidence"]["developer_regression_command"], "make test-all")
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_build_report_does_not_treat_selector_limited_full_suite_as_full_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            report = build_report(
                vault,
                command=["python", "-m", "pytest", "-m", "not slow"],
                result=_result(returncode=0, stdout="= 7 passed, 3 deselected in 1.00s ="),
                duration_ms=1234,
                suite="full",
                context=_fixed_context(),
            )

            self.assertEqual(report["suite_scope"], "full_suite")
            self.assertFalse(report["represents_full_suite"])
            self.assertEqual(report["full_suite_evidence"]["status"], "not_represented")
            self.assertEqual(
                report["not_full_suite_reason"],
                "pytest selectors limit this execution to a targeted suite subset",
            )
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_unsupported_toolchain_blocks_full_suite_evidence_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            with patch(
                "ops.scripts.test.test_execution_command_runtime._pytest_runtime",
                return_value=_PytestRuntime("3.10.99", "8.3.5", 0, False, False, "a" * 64),
            ):
                report = build_report(
                    vault,
                    command=["python", "-m", "pytest"],
                    result=_result(returncode=0, stdout="= 7 passed in 1.00s ="),
                    duration_ms=1234,
                    suite="pytest",
                    context=_fixed_context(),
                )

            self.assertFalse(report["represents_full_suite"])
            self.assertEqual(report["full_suite_evidence"]["status"], "not_represented")
            self.assertEqual(
                report["execution_environment"]["toolchain_contract"]["release_evidence_effect"],
                "blocked_unsupported_toolchain",
            )
            self.assertIn("unsupported toolchain", report["not_full_suite_reason"])
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_reused_report_validates_schema_and_preserves_existing_pass_counts(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = ["python", "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )

            self.assertTrue(
                reusable_summary_is_current(
                    existing,
                    vault=vault,
                    command=command,
                    suite="unit",
                    collect_nodeids=False,
                    collect_nodeid_digest=None,
                )
            )

            reused = build_reused_report(
                vault,
                existing=existing,
                command=command,
                suite="unit",
                context=RuntimeContext(
                    display_timezone=dt.UTC,
                    clock=lambda: dt.datetime(2026, 4, 30, 0, 0, tzinfo=dt.UTC),
                ),
            )
            schema = load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)

            self.assertEqual(validate_with_schema(reused, schema), [])
            self.assertEqual(reused["summary_mode"], "reused")
            self.assertEqual(reused["reused_from"], "2026-04-29T00:00:00Z")
            self.assertEqual(reused["generated_at"], "2026-04-30T00:00:00Z")
            self.assertEqual(reused["counts"]["passed"], 2)
            self.assertEqual(reused["termination_reason"], "reused_current_summary")

    def test_reuse_diagnostics_report_source_tree_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = ["python", "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            existing["source_tree_fingerprint"] = "stale-fingerprint"

            diagnostics = reuse_currentness_diagnostics(
                existing,
                vault=vault,
                command=command,
                suite="unit",
                collect_nodeids=False,
                collect_nodeid_digest=None,
            )

            self.assertFalse(diagnostics["reusable"])
            self.assertEqual(diagnostics["reason"], REUSE_MISMATCH_SOURCE_TREE)
            self.assertEqual(diagnostics["observed_source_tree_fingerprint"], "stale-fingerprint")
            self.assertTrue(diagnostics["current_source_tree_fingerprint"])

    def test_local_policy_creation_edit_and_removal_invalidate_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            command = ["python", "-m", "pytest"]
            local = vault / "ops/policies/wiki-maintainer-policy.local.yaml"
            for update in ("create", "edit", "remove"):
                with self.subTest(update=update):
                    existing = build_report(
                        vault, command=command, suite="unit", duration_ms=1,
                        result=_result(returncode=0, stdout="1 passed in 0.01s"),
                        context=_fixed_context(),
                    )
                    kwargs = {"vault": vault, "command": command, "suite": "unit", "collect_nodeids": False, "collect_nodeid_digest": None}
                    self.assertTrue(reuse_currentness_diagnostics(existing, **kwargs)["reusable"])
                    if update == "remove":
                        local.unlink()
                    else:
                        local.write_text(f"schema_version: 1\noverrides: {{}}\n# {update}\n", encoding="utf-8")
                    result = reuse_currentness_diagnostics(existing, **kwargs)
                    self.assertFalse(result["reusable"])
                    self.assertFalse(result["result_reusable"])
                    self.assertTrue(result["checks"]["source_tree_fingerprint"])
                    self.assertFalse(result["checks"]["local_corpus_policy"])

    def test_local_policy_drift_blocks_collection_rebind_and_aggregate_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            local = vault / "ops/policies/wiki-maintainer-policy.local.yaml"
            local.write_text("schema_version: 1\noverrides: {}\n", encoding="utf-8")
            summary = build_report(
                vault, command=["python", "-m", "pytest"], suite="unit", duration_ms=1,
                result=_result(returncode=0, stdout="1 passed in 0.01s"), context=_fixed_context(),
            )
            shard_path = "ops/reports/local-policy-shard.json"
            (vault / shard_path).parent.mkdir(parents=True, exist_ok=True)
            (vault / shard_path).write_text(json.dumps(summary), encoding="utf-8")
            aggregate = build_aggregate_report(vault, shard_paths=[shard_path], suite="unit", context=_fixed_context())
            aggregate_path = "ops/reports/local-policy-aggregate.json"
            (vault / aggregate_path).write_text(json.dumps(aggregate), encoding="utf-8")
            self.assertTrue(reusable_aggregate_summary_diagnostics(vault, aggregate_path, suite="unit")["reusable"])
            manifest = build_collection_manifest(
                vault, suite="unit", semantic_command="-m pytest", nodeids=["tests/test_sample.py::test_ok"],
                selection_kind="selector_subset", deselected_tests=[],
                toolchain_fingerprint=summary["toolchain_fingerprint"],
                deselection_lifecycle=summary["deselection_lifecycle"], context=_fixed_context(),
            )
            collection_path = "tmp/local-policy-collection.json"
            write_collection_manifest(vault, manifest, collection_path)
            digest = load_collection_manifest_digest(vault, collection_path, expected_suite="unit", expected_semantic_command="-m pytest")
            self.assertTrue(collection_manifest_reference_is_current(vault, digest))
            local.write_text(local.read_text() + "# changed\n", encoding="utf-8")
            self.assertFalse(collection_manifest_reference_is_current(vault, digest))
            self.assertFalse(collection_manifest_reference_is_rebindable(vault, digest))
            with self.assertRaisesRegex(ValueError, "local corpus policy"):
                load_collection_manifest_digest(vault, collection_path, expected_suite="unit", expected_semantic_command="-m pytest")
            with self.assertRaisesRegex(ValueError, "not same-tree rebindable"):
                rebind_collection_manifest_reference(vault, digest)
            self.assertFalse(reusable_aggregate_summary_diagnostics(vault, aggregate_path, suite="unit")["reusable"])
            rebuilt = build_aggregate_report(vault, shard_paths=[shard_path], suite="unit", context=_fixed_context())
            self.assertEqual(rebuilt["status"], "fail")

    def test_custom_policy_reuse_ignores_default_local_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            custom = vault / "custom-policy.yaml"
            custom.write_bytes((vault / "ops/policies/wiki-maintainer-policy.yaml").read_bytes())
            (vault / "ops/policies/wiki-maintainer-policy.local.yaml").write_text("invalid: [", encoding="utf-8")
            command = ["python", "-m", "pytest"]
            existing = build_report(
                vault, command=command, suite="unit", duration_ms=1,
                result=_result(returncode=0, stdout="1 passed in 0.01s"),
                policy_path="custom-policy.yaml", context=_fixed_context(),
            )
            self.assertTrue(reuse_currentness_diagnostics(
                existing, vault=vault, command=command, suite="unit",
                collect_nodeids=False, collect_nodeid_digest=None,
            )["reusable"])

    def test_reuse_diagnostics_report_revision_mismatch_as_result_reusable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = ["python", "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            existing["source_revision"] = "old-revision"

            diagnostics = reuse_currentness_diagnostics(
                existing,
                vault=vault,
                command=command,
                suite="unit",
                collect_nodeids=False,
                collect_nodeid_digest=None,
            )

            self.assertFalse(diagnostics["reusable"])
            self.assertTrue(diagnostics["result_reusable"])
            self.assertEqual(diagnostics["reason"], REUSE_MISMATCH_SOURCE_REVISION)
            self.assertEqual(diagnostics["observed_source_revision"], "old-revision")

    def test_reuse_diagnostics_treat_executable_path_only_change_as_reusable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            existing_command = ["python", "-m", "pytest", "tests/test_sample.py"]
            current_command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=existing_command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )

            diagnostics = reuse_currentness_diagnostics(
                existing,
                vault=vault,
                command=current_command,
                suite="unit",
                collect_nodeids=False,
                collect_nodeid_digest=None,
            )

            self.assertTrue(diagnostics["reusable"])
            self.assertIsNone(diagnostics["reason"])
            self.assertTrue(diagnostics["executable_path_differs_only"])
            self.assertTrue(
                reusable_summary_is_current(
                    existing,
                    vault=vault,
                    command=current_command,
                    suite="unit",
                    collect_nodeids=False,
                    collect_nodeid_digest=None,
                )
            )

    def test_reuse_requires_an_observable_pytest_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            command = [sys.executable, "-m", "pytest"]
            existing = build_report(
                vault, command=command, result=_result(returncode=0, stdout="1 passed"),
                duration_ms=1, suite="unit", context=_fixed_context(),
            )
            missing_launcher = str(vault / "removed-env" / "python")
            diagnostics = reuse_currentness_diagnostics(
                existing, vault=vault, command=[missing_launcher, *command[1:]],
                suite="unit", collect_nodeids=False, collect_nodeid_digest=None,
            )
            self.assertFalse(diagnostics["reusable"])
            self.assertEqual(diagnostics["reason"], REUSE_MISMATCH_INTERPRETER_TOOLCHAIN)

    def test_interpreter_path_classification_is_portable_and_does_not_record_absolute_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()

            self.assertEqual(classify_interpreter_path(vault, "python3"), "path_lookup")
            self.assertEqual(classify_interpreter_path(vault, ".venv/bin/python"), "repo_virtualenv")
            self.assertEqual(classify_interpreter_path(vault, "tools/python"), "repo_relative")
            self.assertEqual(
                classify_interpreter_path(vault, (vault / ".venv" / "bin" / "python").as_posix()),
                "repo_virtualenv",
            )
            self.assertEqual(classify_interpreter_path(vault, "/opt/venv/bin/python"), "external_virtualenv")

    def test_semantic_command_strips_interpreter_prefix(self) -> None:
        self.assertEqual(
            semantic_command(["python", "-m", "pytest", "tests/test_sample.py"]),
            ["-m", "pytest", "tests/test_sample.py"],
        )
        self.assertEqual(
            semantic_command([".venv/bin/python", "-m", "pytest", "-q"]),
            ["-m", "pytest", "-q"],
        )
        self.assertEqual(
            semantic_command(["/opt/venv/bin/python3", "-m", "pytest"]),
            ["-m", "pytest"],
        )
        self.assertEqual(
            semantic_command(["pytest", "tests/test_sample.py"]),
            ["pytest", "tests/test_sample.py"],
        )
        self.assertEqual(
            semantic_command(["python3", "pytest", "tests/test_sample.py"]),
            ["pytest", "tests/test_sample.py"],
        )
        self.assertEqual(semantic_command([]), [])
        self.assertEqual(semantic_command(["python"]), ["python"])

    def test_resolve_pytest_target_paths_expands_files_directories_and_node_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            (vault / "tests" / "nested").mkdir(parents=True)
            (vault / "tests" / "test_alpha.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
            (vault / "tests" / "nested" / "beta_test.py").write_text(
                "def test_b():\n    pass\n",
                encoding="utf-8",
            )

            targets = resolve_pytest_target_paths(
                vault,
                [
                    "python",
                    "-m",
                    "pytest",
                    "-m",
                    "not slow",
                    "tests/test_alpha.py::test_a",
                    "tests/nested",
                    "-q",
                ],
            )

            self.assertEqual(
                targets,
                [
                    "tests/nested/beta_test.py",
                    "tests/test_alpha.py",
                ],
            )

    def test_collect_pytest_nodeid_digest_records_stable_selector_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            (vault / "tests").mkdir()
            (vault / "tests" / "test_collect_sample.py").write_text(
                "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
                encoding="utf-8",
            )

            with patch(
                "ops.scripts.test.test_execution_summary.collect_pytest_ids",
                return_value=(_result(returncode=0), CollectedInputs("", {}, ["tests/test_collect_sample.py::test_one", "tests/test_collect_sample.py::test_two"])),
            ) as run, patch(
                "ops.scripts.test.test_execution_summary.time.monotonic",
                side_effect=[10.0, 10.25],
            ):
                digest = collect_pytest_nodeid_digest(
                    vault,
                    ["python", "-m", "pytest", "tests/test_collect_sample.py"],
                    timeout_seconds=30,
                )

            self.assertEqual(digest["status"], "collected")
            self.assertEqual(digest["nodeid_count"], 2)
            self.assertRegex(digest["sha256"], r"^[a-f0-9]{64}$")
            self.assertIn("--collect-only", digest["command"])
            self.assertEqual(digest["duration_ms"], 250)
            self.assertEqual(run.call_count, 1)

    def test_collect_pytest_nodeid_digest_collects_selector_free_full_suite(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()

            with patch(
                "ops.scripts.test.test_execution_summary.collect_pytest_ids",
                return_value=(_result(returncode=0), CollectedInputs("", {}, ["tests/test_alpha.py::test_one", "tests/test_beta.py::test_two"])),
            ) as run:
                digest = collect_pytest_nodeid_digest(
                    vault,
                    ["python", "-m", "pytest"],
                    timeout_seconds=30,
                )

            self.assertEqual(digest["status"], "collected")
            self.assertEqual(digest["nodeid_count"], 2)
            self.assertIn("--collect-only", digest["command"])
            self.assertNotIn("tests/test_alpha.py", digest["command"])
            self.assertEqual(run.call_count, 1)

    def test_build_report_checks_nodeid_outcome_count_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            report = build_report(
                vault,
                command=["python", "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed, 1 skipped, 1 xfailed in 1.00s ="),
                duration_ms=1234,
                suite="pytest",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 4,
                    "sha256": "a" * 64,
                    "reason": "",
                    "duration_ms": 250,
                },
            )

            self.assertEqual(report["nodeid_outcome_consistency"]["status"], "pass")
            self.assertEqual(report["nodeid_outcome_consistency"]["outcome_count"], 4)
            self.assertEqual(report["nodeid_outcome_consistency"]["delta"], 0)
            self.assertEqual(
                report["duration_telemetry"],
                {
                    "command_duration_ms": 1234,
                    "collect_only_duration_ms": 250,
                    "total_wall_time_ms": 1484,
                    "total_wall_time_source": "command_plus_collect_only",
                },
            )
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_build_report_exposes_nodeid_outcome_count_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            report = build_report(
                vault,
                command=["python", "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1234,
                suite="pytest",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 3,
                    "sha256": "a" * 64,
                    "reason": "",
                },
            )

            self.assertEqual(report["nodeid_outcome_consistency"]["status"], "fail")
            self.assertEqual(report["nodeid_outcome_consistency"]["delta"], 1)
            self.assertEqual(report["status"], "fail")
            self.assertFalse(report["represents_full_suite"])
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_collect_pytest_nodeid_digest_preserves_deselected_tests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            (vault / "tests").mkdir()
            (vault / "tests" / "test_collect_sample.py").write_text(
                "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
                encoding="utf-8",
            )

            with patch(
                "ops.scripts.test.test_execution_summary.collect_pytest_ids",
                return_value=(_result(returncode=0), CollectedInputs("", {}, ["tests/test_collect_sample.py::test_one"])),
            ) as run:
                digest = collect_pytest_nodeid_digest(
                    vault,
                    [
                        "python",
                        "-m",
                        "pytest",
                        "-m",
                        "not release_sealing",
                        "tests/test_collect_sample.py",
                        "--deselect=tests/test_collect_sample.py::test_two",
                    ],
                    timeout_seconds=30,
                )
            targets = resolve_pytest_target_paths(
                vault,
                [
                    "python",
                    "-m",
                    "pytest",
                    "tests/test_collect_sample.py",
                    "--deselect",
                    "tests/test_collect_sample.py::test_two",
                ],
            )

            self.assertEqual(digest["status"], "collected")
            self.assertEqual(digest["nodeid_count"], 1)
            self.assertIn("-m 'not release_sealing'", digest["command"])
            self.assertIn("--deselect=tests/test_collect_sample.py::test_two", digest["command"])
            self.assertEqual(targets, ["tests/test_collect_sample.py"])
            self.assertEqual(run.call_count, 1)

    def test_build_report_structures_deselected_tests_from_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy_path = vault / "ops" / "policies" / "test-deselections.json"
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/test-deselection-policy.schema.json",
                        "policy_kind": "test_deselection_policy",
                        "deselection_budget": {
                            "max_count": 1,
                            "risk_owner": "runtime-maintainer",
                            "expires_at": "2026-05-14T00:00:00Z",
                            "count_increase_gate_effect": "fail",
                            "expiry_gate_effect": "fail",
                        },
                        "deselected_tests": [
                            {
                                "nodeid": "tests/test_sample.py::test_two",
                                "reason": "self-referential generated artifact assertion",
                                "policy_ref": "ops/policies/test-deselections.json#sample",
                                "risk_owner": "runtime-maintainer",
                                "expires_at": "2026-05-14T00:00:00Z",
                                "release_blocking": False,
                                "expected_to_pass_after_refresh": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            report = build_report(
                vault,
                command=[
                    "python",
                    "-m",
                    "pytest",
                    "tests/test_sample.py",
                    "--deselect=tests/test_sample.py::test_two",
                ],
                result=_result(returncode=0, stdout="= 1 passed, 1 deselected in 1.00s ="),
                duration_ms=1234,
                suite="unit",
                context=_fixed_context(),
                deselection_policy_path="ops/policies/test-deselections.json",
            )

            self.assertEqual(
                report["deselected_tests"],
                [
                    {
                        "nodeid": "tests/test_sample.py::test_two",
                        "reason": "self-referential generated artifact assertion",
                        "policy_ref": "ops/policies/test-deselections.json#sample",
                        "risk_owner": "runtime-maintainer",
                        "expires_at": "2026-05-14T00:00:00Z",
                        "release_blocking": False,
                        "expected_to_pass_after_refresh": True,
                    }
                ],
            )
            self.assertEqual(report["deselection_lifecycle"]["status"], "pass")
            self.assertEqual(report["deselection_lifecycle"]["actual_deselected_count"], 1)
            self.assertIn("deselection_policy", report["input_fingerprints"])
            self.assertIn("deselected_tests", report["input_fingerprints"])
            self.assertIn("deselection_lifecycle", report["input_fingerprints"])
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_deselection_lifecycle_fails_for_expired_or_over_budget_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy_path = vault / "ops" / "policies" / "test-deselections.json"
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/test-deselection-policy.schema.json",
                        "policy_kind": "test_deselection_policy",
                        "deselection_budget": {
                            "max_count": 0,
                            "risk_owner": "runtime-maintainer",
                            "expires_at": "2026-04-29T00:00:00Z",
                            "count_increase_gate_effect": "fail",
                            "expiry_gate_effect": "fail",
                        },
                        "deselected_tests": [
                            {
                                "nodeid": "tests/test_sample.py::test_two",
                                "reason": "temporary self-reference",
                                "policy_ref": "ops/policies/test-deselections.json#sample",
                                "risk_owner": "runtime-maintainer",
                                "expires_at": "2026-04-29T00:00:00Z",
                                "release_blocking": False,
                                "expected_to_pass_after_refresh": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            report = build_report(
                vault,
                command=[
                    "python",
                    "-m",
                    "pytest",
                    "tests/test_sample.py",
                    "--deselect=tests/test_sample.py::test_two",
                ],
                result=_result(returncode=0, stdout="= 1 passed, 1 deselected in 1.00s ="),
                duration_ms=1234,
                suite="unit",
                context=_fixed_context(),
                deselection_policy_path="ops/policies/test-deselections.json",
            )

            lifecycle = report["deselection_lifecycle"]
            blocker_codes = {item["code"] for item in lifecycle["blockers"]}
            self.assertEqual(lifecycle["status"], "fail")
            self.assertTrue(lifecycle["over_budget"])
            self.assertEqual(lifecycle["expired_count"], 1)
            self.assertIn("deselection_budget_exceeded", blocker_codes)
            self.assertIn("expired_deselection", blocker_codes)
            self.assertIn("expired_deselection_budget", blocker_codes)
            self.assertEqual(
                validate_with_schema(report, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_aggregate_report_reuses_shards_without_running_pytest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-shards"
            shard_dir.mkdir(parents=True)
            (vault / "tests").mkdir(exist_ok=True)
            for name in ("alpha", "beta"):
                (vault / f"tests/test_{name}.py").write_text("def test_sample(): pass\n")
            first = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_alpha.py"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="alpha",
                context=_fixed_context(),
            )
            second = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_beta.py"],
                result=_result(returncode=0, stdout="= 3 passed, 1 skipped in 1.00s ="),
                duration_ms=2000,
                suite="beta",
                context=_fixed_context(),
            )
            (shard_dir / "alpha.json").write_text(json.dumps(first, ensure_ascii=False, indent=2), encoding="utf-8")
            (shard_dir / "beta.json").write_text(json.dumps(second, ensure_ascii=False, indent=2), encoding="utf-8")

            aggregate = build_aggregate_report(
                vault,
                shard_paths=[
                    "ops/reports/test-execution-summary-shards/alpha.json",
                    "ops/reports/test-execution-summary-shards/beta.json",
                ],
                suite="report-contract-summary",
                context=_fixed_context(),
            )

            self.assertEqual(aggregate["summary_mode"], "aggregate")
            self.assertEqual(aggregate["suite_scope"], "report_contract_summary")
            self.assertFalse(aggregate["represents_full_suite"])
            self.assertIn("report-contract-summary", aggregate["not_full_suite_reason"])
            self.assertEqual(aggregate["full_suite_evidence"]["status"], "not_represented")
            self.assertEqual(aggregate["status"], "pass")
            self.assertEqual(aggregate["counts"]["passed"], 5)
            self.assertEqual(aggregate["counts"]["skipped"], 1)
            self.assertEqual(aggregate["duration_ms"], 3000)
            self.assertEqual(
                aggregate["duration_telemetry"],
                {
                    "command_duration_ms": 3000,
                    "collect_only_duration_ms": 0,
                    "total_wall_time_ms": 3000,
                    "total_wall_time_source": "command_plus_collect_only",
                },
            )
            self.assertEqual(len(aggregate["shards"]), 2)
            self.assertIn("shard_1", aggregate["input_fingerprints"])
            self.assertEqual(
                aggregate["shards"],
                [
                    {
                        "path": "ops/reports/test-execution-summary-shards/alpha.json",
                        "suite": "alpha",
                        "status": "pass",
                        "generated_at": "2026-04-29T00:00:00Z",
                        "duration_ms": 1000,
                        "counts": {
                            "passed": 2,
                            "failed": 0,
                            "errors": 0,
                            "skipped": 0,
                            "xfailed": 0,
                            "xpassed": 0,
                            "warnings": 0,
                            "subtests_passed": 0,
                        },
                        "represents_full_suite": False,
                    },
                    {
                        "path": "ops/reports/test-execution-summary-shards/beta.json",
                        "suite": "beta",
                        "status": "pass",
                        "generated_at": "2026-04-29T00:00:00Z",
                        "duration_ms": 2000,
                        "counts": {
                            "passed": 3,
                            "failed": 0,
                            "errors": 0,
                            "skipped": 1,
                            "xfailed": 0,
                            "xpassed": 0,
                            "warnings": 0,
                            "subtests_passed": 0,
                        },
                        "represents_full_suite": False,
                    },
                ],
            )
            self.assertEqual(
                validate_with_schema(aggregate, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_aggregate_report_falls_back_to_duration_ms_for_legacy_shards(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-shards"
            shard_dir.mkdir(parents=True)
            modern = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_alpha.py"],
                result=_result(returncode=0, stdout="= 1 passed in 1.00s ="),
                duration_ms=1000,
                suite="alpha",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q tests/test_alpha.py",
                    "nodeid_count": 1,
                    "sha256": "a" * 64,
                    "reason": "",
                    "duration_ms": 250,
                },
            )
            legacy = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_beta.py"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=2000,
                suite="beta",
                context=_fixed_context(),
            )
            legacy.pop("duration_telemetry")
            (shard_dir / "alpha.json").write_text(json.dumps(modern, ensure_ascii=False, indent=2), encoding="utf-8")
            (shard_dir / "beta.json").write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")

            aggregate = build_aggregate_report(
                vault,
                shard_paths=[
                    "ops/reports/test-execution-summary-shards/alpha.json",
                    "ops/reports/test-execution-summary-shards/beta.json",
                ],
                suite="report-contract-summary",
                context=_fixed_context(),
            )

            self.assertEqual(
                aggregate["duration_telemetry"],
                {
                    "command_duration_ms": 3000,
                    "collect_only_duration_ms": 250,
                    "total_wall_time_ms": 3250,
                    "total_wall_time_source": "command_plus_collect_only",
                },
            )
            self.assertEqual(
                validate_with_schema(aggregate, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_aggregate_report_marks_full_suite_only_when_every_shard_represents_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-full-shards"
            shard_dir.mkdir(parents=True)

            shard = build_report(
                vault,
                command=["python", "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="full-shard-1",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 2,
                    "sha256": "a" * 64,
                    "reason": "",
                    "duration_ms": 250,
                },
            )
            (shard_dir / "full-suite-shard-1.json").write_text(
                json.dumps(shard, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            aggregate = build_aggregate_report(
                vault,
                shard_paths=["ops/reports/test-execution-summary-full-shards/full-suite-shard-1.json"],
                suite="full",
                context=_fixed_context(),
            )

            self.assertEqual(aggregate["summary_mode"], "aggregate")
            self.assertEqual(aggregate["suite_scope"], "full_suite")
            self.assertTrue(aggregate["represents_full_suite"])
            self.assertEqual(aggregate["not_full_suite_reason"], "")
            self.assertEqual(aggregate["full_suite_evidence"]["status"], "represented")
            self.assertEqual(aggregate["pytest_collect_nodeid_digest"]["status"], "collected")
            self.assertEqual(aggregate["pytest_collect_nodeid_digest"]["nodeid_count"], 2)
            self.assertEqual(aggregate["pytest_collect_nodeid_digest"]["duration_ms"], 250)
            self.assertEqual(
                aggregate["duration_telemetry"],
                {
                    "command_duration_ms": 1000,
                    "collect_only_duration_ms": 250,
                    "total_wall_time_ms": 1250,
                    "total_wall_time_source": "command_plus_collect_only",
                },
            )
            self.assertEqual(aggregate["nodeid_outcome_consistency"]["status"], "pass")
            self.assertEqual(
                set(aggregate["nodeid_outcome_consistency"]),
                {
                    "status",
                    "nodeid_count",
                    "outcome_count",
                    "counted_outcomes",
                    "delta",
                    "reason",
                },
            )
            self.assertEqual(aggregate["shards"][0]["represents_full_suite"], True)
            self.assertEqual(
                validate_with_schema(aggregate, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)),
                [],
            )

    def test_cli_only_reuses_shards_when_aggregate_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            tests = vault / "tests"
            tests.mkdir()
            (tests / "test_sample.py").write_text("def test_sample(): pass\n")
            (tests / "test_alpha.py").write_text("def test_alpha(): pass\n")
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-shards"
            shard_dir.mkdir(parents=True)
            shard = build_report(
                vault,
                command=["python", "-m", "pytest", "tests/test_alpha.py"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="alpha",
                context=_fixed_context(),
            )
            (shard_dir / "alpha.json").write_text(json.dumps(shard, ensure_ascii=False, indent=2), encoding="utf-8")
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"

            returncode = summary_main(
                [
                    "--vault",
                    str(vault),
                    "--out",
                    "ops/reports/test-execution-summary.json",
                    "--suite",
                    "unit",
                    "--",
                    sys.executable,
                    "-m",
                    "pytest",
                    "tests/test_sample.py",
                ]
            )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertNotEqual(payload.get("summary_mode"), "aggregate")
            self.assertEqual(payload["counts"]["passed"], 1)

    def test_cli_non_aggregate_requires_explicit_test_command(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            with (
                patch("ops.scripts.test.test_execution_summary.execute_test_command") as run,
                redirect_stderr(io.StringIO()) as stderr,
                self.assertRaises(SystemExit) as raised,
            ):
                summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "unit",
                    ]
                )

            self.assertEqual(raised.exception.code, 2)
            self.assertIn("test command required for non-aggregate summaries", stderr.getvalue())
            run.assert_not_called()

    def test_cli_reuse_if_current_skips_pytest_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")

            with patch(
                "ops.scripts.test.test_execution_summary.execute_test_command",
                return_value=(_result(returncode=1, stdout="= 1 failed in 0.01s ="), None),
            ) as run:
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "unit",
                        "--reuse-if-current",
                        "--",
                        *command,
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertEqual(run.call_count, 0)
            self.assertEqual(payload["summary_mode"], "reused")
            self.assertEqual(payload["counts"]["passed"], 2)
            self.assertEqual(payload["reused_from"], "2026-04-29T00:00:00Z")

    def test_cli_reuse_if_current_falls_back_when_target_fingerprint_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            test_file.write_text("def test_ok():\n    assert True\n\ndef test_new():\n    assert True\n", encoding="utf-8")

            with patch(
                "ops.scripts.test.test_execution_summary.execute_test_command",
                side_effect=partial(_passing_execution, stdout="= 3 passed in 0.01s ="),
            ) as run:
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "unit",
                        "--reuse-if-current",
                        "--",
                        *command,
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertEqual(run.call_count, 1)
            self.assertNotEqual(payload.get("summary_mode"), "reused")
            self.assertEqual(payload["counts"]["passed"], 3)

    def test_cli_reuse_only_fails_fast_when_source_tree_fingerprint_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
            (vault / "README.md").write_text("# Test\n\nSource tree changed.\n", encoding="utf-8")

            with (
                patch(
                    "ops.scripts.test.test_execution_summary.execute_test_command",
                    side_effect=partial(_passing_execution, stdout="= 3 passed in 0.01s ="),
                ) as run,
                patch(
                    "ops.scripts.test.test_execution_summary.collect_pytest_nodeid_digest"
                ) as collect,
            ):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    returncode = summary_main(
                        [
                            "--vault",
                            str(vault),
                            "--out",
                            "tmp/test-execution-summary-check.json",
                            "--suite",
                            "unit",
                            "--collect-nodeids",
                            "--reuse-if-current",
                            "--reuse-only",
                            "--refresh-revision-if-same-tree",
                            "--reuse-from",
                            "ops/reports/test-execution-summary.json",
                            "--",
                            *command,
                        ]
                    )

            self.assertEqual(returncode, 1)
            self.assertEqual(run.call_count, 0)
            self.assertEqual(collect.call_count, 0)
            self.assertFalse((vault / "tmp" / "test-execution-summary-check.json").exists())
            diagnostics = json.loads(stdout.getvalue())["reuse_diagnostics"]
            self.assertEqual(diagnostics["reason"], REUSE_MISMATCH_SOURCE_TREE)
            self.assertTrue(diagnostics["current_source_tree_fingerprint"])
            self.assertTrue(diagnostics["observed_source_tree_fingerprint"])

    def test_cli_exact_reuse_only_is_no_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests/test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            canonical = vault / "ops/reports/test-execution-summary.json"
            canonical.parent.mkdir(parents=True, exist_ok=True)
            canonical.write_text(json.dumps(existing), encoding="utf-8")
            before_bytes = canonical.read_bytes()
            before_mtime = canonical.stat().st_mtime_ns
            check_out = vault / "tmp/test-execution-summary-check.json"

            with (
                patch("ops.scripts.test.test_execution_summary.execute_test_command") as run,
                patch(
                    "ops.scripts.test.test_execution_summary.collect_pytest_nodeid_digest"
                ) as collect,
                patch("ops.scripts.test.test_execution_summary.write_report") as write,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "tmp/test-execution-summary-check.json",
                        "--suite",
                        "unit",
                        "--reuse-only",
                        "--reuse-from",
                        "ops/reports/test-execution-summary.json",
                        "--",
                        *command,
                    ]
                )

            diagnostics = json.loads(stdout.getvalue())
            self.assertEqual(returncode, 0)
            self.assertEqual(diagnostics["write_status"], "not_written")
            run.assert_not_called()
            collect.assert_not_called()
            write.assert_not_called()
            self.assertFalse(check_out.exists())
            self.assertEqual(canonical.read_bytes(), before_bytes)
            self.assertEqual(canonical.stat().st_mtime_ns, before_mtime)

    def test_cli_reuse_only_fails_fast_when_source_revision_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault,
                command=command,
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="unit",
                context=_fixed_context(),
            )
            existing["source_revision"] = "old-revision"
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")

            with patch(
                "ops.scripts.test.test_execution_summary.execute_test_command",
                side_effect=partial(_passing_execution, stdout="= 3 passed in 0.01s ="),
            ) as run:
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    returncode = summary_main(
                        [
                            "--vault",
                            str(vault),
                            "--out",
                            "tmp/test-execution-summary-check.json",
                            "--suite",
                            "unit",
                            "--reuse-if-current",
                            "--reuse-only",
                            "--reuse-from",
                            "ops/reports/test-execution-summary.json",
                            "--",
                            *command,
                        ]
                    )

            self.assertEqual(returncode, 1)
            self.assertEqual(run.call_count, 0)
            self.assertFalse((vault / "tmp" / "test-execution-summary-check.json").exists())
            diagnostics = json.loads(stdout.getvalue())["reuse_diagnostics"]
            self.assertEqual(diagnostics["reason"], REUSE_MISMATCH_SOURCE_REVISION)
            self.assertTrue(diagnostics["result_reusable"])

    def test_cli_refreshes_revision_stale_same_tree_summary_without_pytest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            test_file = vault / "tests" / "test_sample.py"
            test_file.parent.mkdir(parents=True, exist_ok=True)
            test_file.write_text("def test_one(): pass\ndef test_two(): pass\n", encoding="utf-8")
            command = [sys.executable, "-m", "pytest", "tests/test_sample.py"]
            existing = build_report(
                vault, command=command, result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000, suite="unit", context=_fixed_context(), collect_nodeids=True,
                collect_nodeid_digest=collect_pytest_nodeid_digest(vault, command, timeout_seconds=30),
            )
            existing["source_revision"] = "old-revision"
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")

            with (
                patch(
                    "ops.scripts.test.test_execution_summary.execute_test_command",
                    return_value=(_result(returncode=1, stdout="= 1 failed in 0.01s ="), None),
                ) as run,
                patch(
                    "ops.scripts.test.test_execution_summary.collect_pytest_nodeid_digest"
                ) as collect,
            ):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "unit",
                        "--collect-nodeids",
                        "--reuse-if-current",
                        "--reuse-only",
                        "--refresh-revision-if-same-tree",
                        "--",
                        *command,
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertEqual(run.call_count, 0)
            self.assertEqual(collect.call_count, 0)
            self.assertEqual(payload["summary_mode"], "reused")
            self.assertEqual(payload["source_revision"], "source_package_without_git")
            self.assertEqual(payload["counts"]["passed"], 2)

    def test_cli_aggregate_reuse_only_fails_fast_when_full_suite_evidence_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard = build_report(
                vault,
                command=[sys.executable, "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="full-shard-1",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 2,
                    "sha256": "a" * 64,
                    "reason": "",
                },
            )
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-full-shards"
            shard_dir.mkdir(parents=True)
            (shard_dir / "full-suite-shard-1.json").write_text(
                json.dumps(shard, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            aggregate = build_aggregate_report(
                vault,
                shard_paths=["ops/reports/test-execution-summary-full-shards/full-suite-shard-1.json"],
                suite="full",
                context=_fixed_context(),
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary-full.json"
            out_path.write_text(json.dumps(aggregate, ensure_ascii=False, indent=2), encoding="utf-8")
            (vault / "README.md").write_text("# Test\n\nSource tree changed.\n", encoding="utf-8")

            returncode = summary_main(
                [
                    "--vault",
                    str(vault),
                    "--out",
                    "tmp/test-execution-summary-full-check.json",
                    "--suite",
                    "full",
                    "--aggregate",
                    "--reuse-if-current",
                    "--reuse-only",
                    "--reuse-from",
                    "ops/reports/test-execution-summary-full.json",
                ]
            )

            self.assertEqual(returncode, 1)
            self.assertFalse((vault / "tmp" / "test-execution-summary-full-check.json").exists())

    def test_cli_aggregate_reuse_only_fails_fast_when_source_revision_is_stale(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard = build_report(
                vault,
                command=[sys.executable, "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="full-shard-1",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 2,
                    "sha256": "a" * 64,
                    "reason": "",
                },
            )
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-full-shards"
            shard_dir.mkdir(parents=True)
            (shard_dir / "full-suite-shard-1.json").write_text(
                json.dumps(shard, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            aggregate = build_aggregate_report(
                vault,
                shard_paths=["ops/reports/test-execution-summary-full-shards/full-suite-shard-1.json"],
                suite="full",
                context=_fixed_context(),
            )
            aggregate["source_revision"] = "old-revision"
            out_path = vault / "ops" / "reports" / "test-execution-summary-full.json"
            out_path.write_text(json.dumps(aggregate, ensure_ascii=False, indent=2), encoding="utf-8")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "tmp/test-execution-summary-full-check.json",
                        "--suite",
                        "full",
                        "--aggregate",
                        "--reuse-if-current",
                        "--reuse-only",
                        "--reuse-from",
                        "ops/reports/test-execution-summary-full.json",
                    ]
                )

            self.assertEqual(returncode, 1)
            self.assertFalse((vault / "tmp" / "test-execution-summary-full-check.json").exists())
            diagnostics = json.loads(stdout.getvalue())["reuse_diagnostics"]
            self.assertEqual(diagnostics["reason"], "not_current:source_revision")
            self.assertTrue(diagnostics["result_reusable"])

    def test_cli_aggregate_refreshes_revision_stale_same_tree_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            (vault / "tests").mkdir(exist_ok=True)
            (vault / "tests/test_sample.py").write_text("def test_one(): pass\ndef test_two(): pass\n")
            manifest_path = vault / "build/release-payloads/test-execution-summary-full.collection.json"
            self.assertEqual(summary_main([
                "--vault", str(vault), "--suite", "full-shard-1", "--collect-nodeids", "--collection-only",
                "--out", str(manifest_path), "--", sys.executable, "-m", "pytest",
            ]), 0)
            digest = load_collection_manifest_digest(
                vault, str(manifest_path), expected_suite="full-shard-1", expected_semantic_command="-m pytest",
            )
            manifest = json.loads(manifest_path.read_bytes())
            manifest["source_revision"] = "old-revision"
            digest.update(write_collection_manifest(vault, manifest, manifest_path))
            shard = build_report(
                vault,
                command=[sys.executable, "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="full-shard-1",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest=digest,
            )
            shard["source_revision"] = "old-revision"
            shard_dir = vault / "ops" / "reports" / "custom-shards"
            shard_dir.mkdir(parents=True)
            (shard_dir / "full-suite-shard-1.json").write_text(
                json.dumps(shard, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            aggregate = build_aggregate_report(
                vault,
                shard_paths=["ops/reports/custom-shards/full-suite-shard-1.json"],
                suite="full",
                context=_fixed_context(),
            )
            aggregate["source_revision"] = "old-revision"
            out_path = vault / "ops" / "reports" / "test-execution-summary-full.json"
            out_path.write_text(json.dumps(aggregate, ensure_ascii=False, indent=2), encoding="utf-8")

            self.assertFalse(
                collection_manifest_reference_is_current(
                    vault, aggregate["pytest_collect_nodeid_digest"]
                )
            )
            self.assertTrue(
                collection_manifest_reference_is_rebindable(
                    vault, aggregate["pytest_collect_nodeid_digest"]
                )
            )

            returncode = summary_main(
                [
                    "--vault",
                    str(vault),
                    "--out",
                    "ops/reports/test-execution-summary-full.json",
                    "--suite",
                    "full",
                    "--aggregate",
                    "--reuse-if-current",
                    "--refresh-revision-if-same-tree",
                    "--reuse-from",
                    "ops/reports/test-execution-summary-full.json",
                ]
            )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertEqual(payload["shards"], aggregate["shards"])
            self.assertEqual(payload["source_revision"], "source_package_without_git")
            self.assertEqual(payload["source_tree_fingerprint"], shard["source_tree_fingerprint"])
            self.assertEqual(payload["counts"]["passed"], 2)
            self.assertEqual(json.loads(manifest_path.read_bytes()), manifest)
            self.assertEqual(hashlib.sha256(manifest_path.read_bytes()).hexdigest(), digest["manifest_sha256"])
            rebound_manifest = json.loads((vault / payload["pytest_collect_nodeid_digest"]["manifest_path"]).read_bytes())
            self.assertEqual(
                rebound_manifest["source_revision"], "source_package_without_git"
            )
            self.assertEqual(
                payload["pytest_collect_nodeid_digest"]["source_revision"],
                "source_package_without_git",
            )
            self.assertTrue(
                collection_manifest_reference_is_current(
                    vault, payload["pytest_collect_nodeid_digest"]
                )
            )
            self.assertTrue(
                reusable_aggregate_summary_diagnostics(
                    vault, out_path, suite="full"
                )["reusable"]
            )

    def test_make_full_revision_rebind_preserves_current_and_replaces_stale_revision(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard = build_report(
                vault,
                command=[sys.executable, "-m", "pytest"],
                result=_result(returncode=0, stdout="= 2 passed in 1.00s ="),
                duration_ms=1000,
                suite="full-shard-1",
                context=_fixed_context(),
                collect_nodeids=True,
                collect_nodeid_digest={
                    "status": "collected",
                    "command": "python -m pytest --collect-only -q",
                    "nodeid_count": 2,
                    "sha256": "a" * 64,
                    "reason": "",
                },
            )
            shard_dir = vault / "ops" / "reports" / "test-execution-summary-full-shards"
            shard_dir.mkdir(parents=True)
            (shard_dir / "full-suite-shard-1.json").write_text(
                json.dumps(shard, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            aggregate = build_aggregate_report(
                vault,
                shard_paths=[
                    "ops/reports/test-execution-summary-full-shards/full-suite-shard-1.json"
                ],
                suite="full",
                context=_fixed_context(),
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary-full.json"
            out_path.write_text(
                json.dumps(aggregate, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            candidate_path = vault / "tmp" / "test-execution-summary-full.candidate.json"
            candidate_path.parent.mkdir(parents=True)
            candidate_path.write_text('{"stale": true}\n', encoding="utf-8")

            before_bytes = out_path.read_bytes()
            before_mtime_ns = out_path.stat().st_mtime_ns
            # A release run can set these Make variables for its own artifacts.
            # Both rebind checks must read and write only the seeded vault.
            rebind_command = [
                "make", "-s", "test-execution-summary-full-revision-rebind",
                f"VAULT={vault}", f"PYTHON={sys.executable}",
                "TEST_EXECUTION_SUMMARY_FULL_PYTEST_FLAGS=",
                f"PYTHONDONTWRITEBYTECODE={os.getenv('PYTHONDONTWRITEBYTECODE', '')}",
                f"PYTEST_DISABLE_PLUGIN_AUTOLOAD={os.getenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '')}",
                f"TEST_EXECUTION_SUMMARY_FULL_OUT={out_path}",
                f"TEST_EXECUTION_SUMMARY_FULL_REUSE_FROM={out_path}",
                f"TEST_EXECUTION_SUMMARY_FULL_SHARD_DIR={shard_dir}",
                f"TEST_EXECUTION_SUMMARY_FULL_CANDIDATE_OUT={candidate_path}",
            ]
            current_result = subprocess.run(
                rebind_command, cwd=REPO_ROOT, text=True, capture_output=True, timeout=30,
            )

            self.assertEqual(current_result.returncode, 0, current_result.stderr)
            self.assertFalse(candidate_path.exists())
            self.assertEqual(out_path.read_bytes(), before_bytes)
            self.assertEqual(out_path.stat().st_mtime_ns, before_mtime_ns)

            aggregate["source_revision"] = "old-revision"
            out_path.write_text(
                json.dumps(aggregate, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            candidate_path.write_text('{"stale": true}\n', encoding="utf-8")
            stale_result = subprocess.run(
                rebind_command, cwd=REPO_ROOT, text=True, capture_output=True, timeout=30,
            )
            rebound = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(stale_result.returncode, 0, stale_result.stderr)
            self.assertFalse(candidate_path.exists())
            self.assertEqual(rebound["source_revision"], "source_package_without_git")
            self.assertEqual(rebound["source_tree_fingerprint"], shard["source_tree_fingerprint"])
            self.assertEqual(rebound["counts"]["passed"], 2)

    def test_cli_preserves_deselection_policy_in_written_report(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            (vault / "tests").mkdir()
            (vault / "tests" / "test_sample.py").write_text(
                "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n",
                encoding="utf-8",
            )
            policy_path = vault / "ops" / "policies" / "test-deselections.json"
            policy_path.parent.mkdir(parents=True, exist_ok=True)
            policy_path.write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/test-deselection-policy.schema.json",
                        "policy_kind": "test_deselection_policy",
                        "deselection_budget": {
                            "max_count": 1,
                            "risk_owner": "runtime-maintainer",
                            "expires_at": "2026-05-14T00:00:00Z",
                            "count_increase_gate_effect": "fail",
                            "expiry_gate_effect": "fail",
                        },
                        "deselected_tests": [
                            {
                                "nodeid": "tests/test_sample.py::test_two",
                                "reason": "self-referential generated artifact assertion",
                                "policy_ref": "ops/policies/test-deselections.json#sample",
                                "risk_owner": "runtime-maintainer",
                                "expires_at": "2026-05-14T00:00:00Z",
                                "release_blocking": False,
                                "expected_to_pass_after_refresh": True,
                            }
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"

            with (
                patch("ops.scripts.test.test_execution_summary.RuntimeContext.from_policy", return_value=_fixed_context()),
                patch(
                    "ops.scripts.test.test_execution_summary.execute_test_command",
                    side_effect=partial(_passing_execution, stdout="= 1 passed, 1 deselected in 0.01s ="),
                ),
            ):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "unit",
                        "--deselection-policy",
                        "ops/policies/test-deselections.json",
                        "--",
                        sys.executable,
                        "-m",
                        "pytest",
                        "tests/test_sample.py",
                        "--deselect=tests/test_sample.py::test_two",
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertIn("--deselection-policy ops/policies/test-deselections.json", payload["source_command"])
            self.assertEqual(payload["deselected_tests"][0]["policy_ref"], "ops/policies/test-deselections.json#sample")
            self.assertEqual(payload["deselected_tests"][0]["release_blocking"], False)
            self.assertEqual(payload["deselection_lifecycle"]["status"], "pass")

    def test_cli_records_junit_and_execution_log_digests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            junit_path = vault / "tmp" / "pytest.xml"
            log_path = vault / "tmp" / "pytest.log"
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"

            def fake_run(command: list[str], *, cwd: Path, timeout_seconds: int, **_kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs]:
                junit_path.parent.mkdir(parents=True, exist_ok=True)
                junit_path.write_text("<testsuite tests='3'></testsuite>\n", encoding="utf-8")
                return _passing_execution(command, cwd=cwd, stdout="= 1 passed, 2 subtests passed in 0.01s =")

            with patch("ops.scripts.test.test_execution_summary.execute_test_command", side_effect=fake_run):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "pytest",
                        "--junit-xml-path",
                        "tmp/pytest.xml",
                        "--execution-log-out",
                        "tmp/pytest.log",
                        "--",
                        sys.executable,
                        "-m",
                        "pytest",
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 0)
            self.assertTrue(log_path.exists())
            artifacts = {item["kind"]: item for item in payload["evidence_artifacts"]}
            self.assertEqual(set(artifacts), {"junit_xml", "execution_log"})
            self.assertTrue(artifacts["junit_xml"]["exists"])
            self.assertTrue(artifacts["execution_log"]["exists"])
            self.assertRegex(artifacts["junit_xml"]["sha256"], r"^[a-f0-9]{64}$")
            self.assertRegex(artifacts["execution_log"]["sha256"], r"^[a-f0-9]{64}$")
            self.assertEqual(artifacts["junit_xml"]["consistency_status"], "pass")
            self.assertEqual(payload["counts"]["subtests_passed"], 2)
            self.assertEqual(artifacts["junit_xml"]["observed_count"], 3)
            self.assertEqual(artifacts["junit_xml"]["expected_count"], 3)
            self.assertEqual(validate_with_schema(payload, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)), [])

    def test_cli_blocks_junit_count_mismatch_as_invalid_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            junit_path = vault / "tmp" / "pytest.xml"
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"

            def fake_run(command: list[str], *, cwd: Path, timeout_seconds: int, **_kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs]:
                junit_path.parent.mkdir(parents=True, exist_ok=True)
                junit_path.write_text("<testsuite tests='1'></testsuite>\n", encoding="utf-8")
                return _passing_execution(command, cwd=cwd, stdout="= 2 passed, 1 subtest passed in 0.01s =")

            with patch("ops.scripts.test.test_execution_summary.execute_test_command", side_effect=fake_run):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "pytest",
                        "--junit-xml-path",
                        "tmp/pytest.xml",
                        "--",
                        sys.executable,
                        "-m",
                        "pytest",
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))
            artifacts = {item["kind"]: item for item in payload["evidence_artifacts"]}

            self.assertEqual(returncode, 1)
            self.assertEqual(payload["status"], "fail")
            self.assertFalse(payload["represents_full_suite"])
            self.assertEqual(payload["returncode"], 0)
            self.assertEqual(artifacts["junit_xml"]["consistency_status"], "attention")
            self.assertEqual(artifacts["junit_xml"]["observed_count"], 1)
            self.assertEqual(artifacts["junit_xml"]["expected_count"], 3)
            self.assertIn("does not match", artifacts["junit_xml"]["consistency_reason"])
            self.assertEqual(validate_with_schema(payload, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)), [])

    def test_cli_records_failed_and_error_nodeids_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            failed_nodeids_path = vault / "tmp" / "failed-nodeids.txt"
            out_path = vault / "ops" / "reports" / "test-execution-summary.json"

            with patch(
                "ops.scripts.test.test_execution_summary.execute_test_command",
                return_value=(_result(
                    returncode=1,
                    stdout=(
                        "FAILED tests/test_sample.py::test_one - AssertionError: boom\n"
                        "ERROR tests/test_sample.py::test_two - RuntimeError: nope\n"
                        "= 1 failed, 1 error in 0.01s =\n"
                    ),
                ), None),
            ):
                returncode = summary_main(
                    [
                        "--vault",
                        str(vault),
                        "--out",
                        "ops/reports/test-execution-summary.json",
                        "--suite",
                        "pytest",
                        "--failed-nodeids-out",
                        "tmp/failed-nodeids.txt",
                        "--",
                        sys.executable,
                        "-m",
                        "pytest",
                        "tests/test_sample.py",
                    ]
                )
            payload = json.loads(out_path.read_text(encoding="utf-8"))

            self.assertEqual(returncode, 1)
            self.assertTrue(failed_nodeids_path.exists())
            self.assertEqual(
                failed_nodeids_path.read_text(encoding="utf-8"),
                "tests/test_sample.py::test_one\ntests/test_sample.py::test_two\n",
            )
            artifacts = {item["kind"]: item for item in payload["evidence_artifacts"]}
            self.assertIn("failed_nodeids", artifacts)
            self.assertEqual(artifacts["failed_nodeids"]["path"], "tmp/failed-nodeids.txt")
            self.assertTrue(artifacts["failed_nodeids"]["exists"])
            self.assertRegex(artifacts["failed_nodeids"]["sha256"], r"^[a-f0-9]{64}$")
            self.assertEqual(artifacts["failed_nodeids"]["consistency_status"], "pass")
            self.assertEqual(artifacts["failed_nodeids"]["observed_count"], 2)
            self.assertEqual(artifacts["failed_nodeids"]["expected_count"], 2)
            self.assertEqual(validate_with_schema(payload, load_schema(vault / TEST_EXECUTION_SUMMARY_SCHEMA_PATH)), [])


if __name__ == "__main__":
    unittest.main()
