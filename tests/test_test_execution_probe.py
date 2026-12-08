from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest

from ops.scripts.test.test_execution_summary import (
    collect_pytest_nodeid_digest,
    main as summary_main,
)
from tests.execution_summary_test_support import (
    _symlink,
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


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
