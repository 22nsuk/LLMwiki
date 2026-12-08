from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ops.scripts.core.command_runtime import run_with_timeout
from ops.scripts.test.test_execution_command_runtime import (
    execute_test_command,
    probe_collected_inputs,
)
from ops.scripts.test.test_execution_summary import main as summary_main
from tests.execution_summary_test_support import (
    python_for_test_commands as python_for_test_commands,
)
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [pytest.mark.report_contract, pytest.mark.report_contract_core]


@pytest.mark.parametrize("workers", [0, 2], ids=["serial", "xdist"])
def test_item_evidence_agrees_across_collection_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: int,
) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    seed_minimal_vault(vault)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    wrapper = tmp_path / "wrapper_support.py"
    wrapper.write_text(
        "from functools import wraps\n"
        "def wrap(func):\n"
        "    @wraps(func)\n"
        "    def wrapped(*args, **kwargs): return func(*args, **kwargs)\n"
        "    return wrapped\n",
        encoding="utf-8",
    )
    (vault / "test_case.py").write_text(
        "import pytest\nfrom wrapper_support import wrap\n"
        "shared = []\n"
        "@pytest.fixture\ndef answer(): return 42\n"
        "@pytest.fixture\ndef dependent(answer, request): return request.getfixturevalue('answer')\n"
        "@pytest.mark.parametrize('value', [shared, shared], ids=['first', 'second'])\n"
        "@wrap\ndef test_case(value, dependent): assert value == [] and dependent == 42\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider"]
    if workers:
        command.extend(["-p", "xdist.plugin", "-n", str(workers)])
    collected = probe_collected_inputs(vault, command, timeout_seconds=30)
    assert collected is not None
    result, executed = execute_test_command(
        command, observe=True, cwd=vault, timeout_seconds=30, runner=run_with_timeout,
    )
    assert result.returncode == 0
    assert executed is not None
    assert not executed.execution_blocker
    expected = ["test_case.py::test_case[first]", "test_case.py::test_case[second]"]
    assert collected.nodeids == executed.nodeids == expected
    assert set(collected.outcome_marks) == set(expected)
    assert executed.outcome_marks == collected.outcome_marks
    assert executed.files == collected.files
    assert collected.files[str(wrapper)] == hashlib.sha256(wrapper.read_bytes()).hexdigest()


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
