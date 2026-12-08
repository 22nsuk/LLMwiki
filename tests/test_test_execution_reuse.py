from __future__ import annotations

import hashlib
import json
import sys
from functools import partial
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import hypothesis.strategies as st
import pytest
from hypothesis import given

from ops.scripts.test.test_execution_aggregate_runtime import (
    reusable_aggregate_summary_diagnostics,
)
from ops.scripts.test.test_execution_command_runtime import probe_collected_inputs
from ops.scripts.test.test_execution_summary import (
    REUSE_MISMATCH_COMMAND_IDENTITY,
    REUSE_MISMATCH_INTERPRETER_TOOLCHAIN,
    REUSE_MISMATCH_MISSING_SUMMARY,
    REUSE_MISMATCH_SOURCE_REVISION,
    REUSE_MISMATCH_SOURCE_TREE,
    build_aggregate_report,
    build_report,
    build_reused_report,
    main as summary_main,
    reuse_currentness_diagnostics,
    reuse_currentness_diagnostics_from_state,
)
from tests.execution_summary_test_support import (
    _fixed_context,
    _passing_execution,
    _result,
    _symlink,
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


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
    with patch("ops.scripts.test.test_execution_summary.execution_environment_and_targets") as probe:
        diagnostics = reuse_currentness_diagnostics(
            report, vault=tmp_path, command=command, suite="unit",
            collect_nodeids=False, collect_nodeid_digest=None,
        )
    probe.assert_not_called()
    assert diagnostics["reason"] == REUSE_MISMATCH_INTERPRETER_TOOLCHAIN
    with pytest.raises(ValueError, match="launcher fingerprint"):
        build_reused_report(tmp_path, existing=report, command=command, suite="unit")
    path = tmp_path / "ops/reports/shard.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")
    aggregate = build_aggregate_report(tmp_path, shard_paths=["ops/reports/shard.json"], suite="unit")
    assert aggregate["status"] == "fail"


def test_direct_reuse_rejects_ineligible_evidence_before_collection(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    command = [sys.executable, "-m", "pytest"]
    report = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1, context=_fixed_context(),
        result=_result(returncode=0, stdout="1 passed"),
    )
    cases = (
        ({}, REUSE_MISMATCH_MISSING_SUMMARY, "status"),
        ({**report, "status": "fail"}, REUSE_MISMATCH_MISSING_SUMMARY, "status"),
        ({**report, "suite": "other"}, REUSE_MISMATCH_COMMAND_IDENTITY, "suite"),
        ({**report, "semantic_command": "-m pytest other.py"}, REUSE_MISMATCH_COMMAND_IDENTITY, "semantic_command"),
        ({**report, "evidence_artifact_consistency": {"status": "fail"}}, REUSE_MISMATCH_COMMAND_IDENTITY, "execution_evidence"),
        ({**report, "toolchain_fingerprint": "unavailable"}, REUSE_MISMATCH_INTERPRETER_TOOLCHAIN, "toolchain_fingerprint"),
    )
    with patch("ops.scripts.test.test_execution_summary.execution_environment_and_targets") as probe:
        for existing, reason, failed in cases:
            diagnostics = reuse_currentness_diagnostics(
                existing, vault=tmp_path, command=command, suite="unit",
                collect_nodeids=False, collect_nodeid_digest=None,
            )
            assert diagnostics["reason"] == reason
            assert diagnostics["checks"][failed] is False
            assert diagnostics["reusable"] is False
            assert diagnostics["result_reusable"] is False
            assert "test_target_fingerprints" not in diagnostics["checks"]
        probe.assert_not_called()


@pytest.mark.parametrize("kind", ["missing", "malformed"])
def test_aggregate_reuse_only_rejects_unavailable_summary_without_collection(
    tmp_path: Path, kind: str, capsys: pytest.CaptureFixture[str],
) -> None:
    seed_minimal_vault(tmp_path)
    source = tmp_path / "tmp/aggregate.json"
    if kind == "malformed":
        source.parent.mkdir(exist_ok=True)
        source.write_text("{", encoding="utf-8")
    with patch("ops.scripts.test.test_execution_aggregate_runtime.requested_aggregate_inputs") as probe:
        diagnostics = reusable_aggregate_summary_diagnostics(tmp_path, source, suite="unit")
        assert diagnostics["reusable"] is False
        assert diagnostics["reason"].startswith("summary_unavailable:")
        assert summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--aggregate", "--reuse-only",
            "--reuse-from", str(source), "--out", "tmp/reused.json",
        ]) == 1
        probe.assert_not_called()
    assert json.loads(capsys.readouterr().out)["reuse_diagnostics"]["reason"] == diagnostics["reason"]
    assert not (tmp_path / "tmp/reused.json").exists()
    if kind == "malformed":
        assert source.read_text(encoding="utf-8") == "{"


def test_aggregate_reuse_only_rejects_invalid_recorded_toolchain_without_collection(tmp_path: Path) -> None:
    seed_minimal_vault(tmp_path)
    command = [sys.executable, "-m", "pytest"]
    report = build_report(
        tmp_path, command=command, suite="unit", duration_ms=1, context=_fixed_context(),
        result=_result(returncode=0, stdout="1 passed"),
    )
    shard_path = tmp_path / "tmp/shard.json"
    shard_path.parent.mkdir(exist_ok=True)
    shard_path.write_text(json.dumps(report), encoding="utf-8")
    aggregate = build_aggregate_report(tmp_path, shard_paths=[str(shard_path)], suite="unit", context=_fixed_context())
    assert aggregate["status"] == "pass"
    aggregate["toolchain_fingerprint"] = "unavailable"
    cache = tmp_path / "tmp/aggregate.json"
    cache.write_text(json.dumps(aggregate), encoding="utf-8")
    before = cache.read_bytes()
    with patch("ops.scripts.test.test_execution_aggregate_runtime.requested_aggregate_inputs") as probe:
        diagnostics = reusable_aggregate_summary_diagnostics(tmp_path, cache, suite="unit")
        assert diagnostics["reason"] == "not_current:toolchain_fingerprint"
        assert diagnostics["result_reusable"] is False
        assert summary_main([
            "--vault", str(tmp_path), "--suite", "unit", "--aggregate", "--reuse-only",
            "--reuse-from", str(cache), "--out", "tmp/reused.json",
            "--refresh-revision-if-same-tree", "--", *command,
        ]) == 1
        probe.assert_not_called()
    assert cache.read_bytes() == before
    assert not (tmp_path / "tmp/reused.json").exists()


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
