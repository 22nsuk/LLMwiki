from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ops.scripts.core.command_runtime import TimedProcessResult
from ops.scripts.test.test_execution_command_runtime import (
    CollectedInputs,
    execute_test_command,
    probe_collected_inputs,
)
from ops.scripts.test.test_execution_summary import main as summary_main
from tests.execution_summary_test_support import (
    REPO_ROOT,
    _result,
    _symlink,
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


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
