from __future__ import annotations

import hashlib
import json
import os
import sys
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ops.scripts.core.artifact_envelope_runtime import local_corpus_policy_is_current
from ops.scripts.core.artifact_freshness_runtime import (
    build_report as build_freshness_report,
)
from ops.scripts.core.command_runtime import TimedProcessResult
from ops.scripts.test.test_execution_aggregate_runtime import (
    reusable_aggregate_summary_diagnostics,
)
from ops.scripts.test.test_execution_command_runtime import CollectedInputs
from ops.scripts.test.test_execution_derivation_runtime import (
    build_collection_manifest,
    collection_manifest_reference_is_current,
    collection_manifest_reference_is_rebindable,
    load_collection_manifest_digest,
    write_collection_manifest,
)
from ops.scripts.test.test_execution_summary import (
    build_aggregate_report,
    build_report,
    build_reused_report,
    collect_pytest_nodeid_digest,
    main as summary_main,
    reuse_currentness_diagnostics,
    semantic_command,
)
from tests.execution_summary_test_support import (
    _fixed_context,
    _passing_execution,
    _result,
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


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
