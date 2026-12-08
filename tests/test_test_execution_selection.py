from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from ops.scripts.test.pytest_evidence_observer import (
    _observe_collection_selection,
)
from ops.scripts.test.test_execution_command_runtime import probe_collected_inputs
from ops.scripts.test.test_execution_summary import (
    build_aggregate_report,
    collect_pytest_nodeid_digest,
    main as summary_main,
)
from tests.execution_summary_test_support import (
    _fixed_context,
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


@pytest.mark.parametrize("fail", [False, True], ids=["normal", "exception"])
def test_collection_selection_restores_dispatch(fail: bool) -> None:
    manager = pytest.PytestPluginManager()
    config = pytest.Config(manager)
    original = manager._inner_hookexec
    changes: dict[str, str] = {}
    try:
        with _observe_collection_selection(config, changes):
            assert manager._inner_hookexec is not original
            if fail:
                raise RuntimeError("collection failed")
    except RuntimeError as exc:
        assert fail and str(exc) == "collection failed"
    else:
        assert not fail
    assert manager._inner_hookexec == original
    assert not changes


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
