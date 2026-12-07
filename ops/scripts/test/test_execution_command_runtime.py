from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from ops.scripts.core.command_runtime import TimedProcessResult, run_with_timeout
from ops.scripts.core.output_runtime import sanitize_report_text
from ops.scripts.core.source_tree_fingerprint_runtime import release_source_file_digests

DEFAULT_COLLECT_TIMEOUT_SECONDS = 300
TAIL_LINE_COUNT = 80
RELEASE_BUILDER_ENVIRONMENT = ".venv clean release-builder"
SUPPORTED_PYTHON_MAJOR_MINOR = ("3.11", "3.12", "3.13", "3.14")
MINIMUM_PYTEST_MAJOR = 8
PYTEST_COUNT_RE = re.compile(
    r"(?P<count>\d+)\s+"
    r"(?:(?P<subtest_label>subtests?)\s+)?"
    r"(?P<label>passed|failed|error|errors|skipped|xfailed|xpassed|warning|warnings)"
)
PYTEST_DESELECTED_RE = re.compile(r"(?P<count>\d+)\s+deselected")
PYTEST_JUNIT_OUTPUT_FLAGS = {"--junit-xml", "--junitxml"}
PYTEST_OPTION_VALUE_FLAGS = {
    *PYTEST_JUNIT_OUTPUT_FLAGS,
    "-c",
    "--config-file",
    "-k",
    "-m",
    "-n",
    "-o",
    "-p",
    "-r",
    "-W",
    "--basetemp",
    "--capture",
    "--confcutdir",
    "--deselect",
    "--ignore",
    "--ignore-glob",
    "--dist",
    "--log-cli-level",
    "--maxfail",
    "--maxprocesses",
    "--max-worker-restart",
    "--override-ini",
    "--rootdir",
    "--tb",
    "--assert",
    "--color",
    "--code-highlight",
    "--durations",
    "--durations-min",
    "--import-mode",
    "--junit-prefix",
    "--junitprefix",
    "--lfnf",
    "--last-failed-no-failures",
    "--log-level",
    "--log-format",
    "--log-date-format",
    "--log-file",
    "--log-file-level",
    "--log-file-format",
    "--log-file-date-format",
    "--pythonwarnings",
    "--show-capture",
    "--verbosity",
}
PYTEST_CACHE_SELECTION_FLAGS = {
    "--lf", "--last-failed", "--sw", "--stepwise", "--sw-skip", "--stepwise-skip",
}
PYTEST_COLLECTION_FILTER_FLAGS = {
    "-k", "-m", "--deselect", "--ignore", "--ignore-glob", *PYTEST_CACHE_SELECTION_FLAGS,
}
PYTEST_BOOLEAN_FLAGS = {
    "-q", "--quiet", "-v", "--verbose", "-s", "-x", "--exitfirst",
    "--cache-clear", "--disable-warnings", "--disable-pytest-warnings",
    "--strict", "--strict-config", "--strict-markers", "--showlocals", "--no-showlocals",
    "--full-trace", "--continue-on-collection-errors", "--noconftest", "--pyargs",
    "--keep-duplicates", "--ff", "--failed-first", "--nf", "--new-first",
    "--collect-only", "--co", "--disable-plugin-autoload", *PYTEST_COLLECTION_FILTER_FLAGS,
} - PYTEST_OPTION_VALUE_FLAGS
PYTEST_PLUGIN_AUTOLOAD_ENV = "PYTEST_DISABLE_PLUGIN_AUTOLOAD"


@dataclass(frozen=True)
class PytestArgument:
    option: str | None
    value: str | None
    tokens: tuple[str, ...]


def _python_option_needs_value(token: str) -> bool:
    # Python accepts short option groups, including a final -W or -X.
    return token == "--check-hash-based-pycs" or re.fullmatch(r"-[^-cmWX]*[WX]", token) is not None


def _pytest_args_start(command: list[str]) -> int | None:
    tokens = iter(enumerate(command))
    for index, item in tokens:
        if _python_option_needs_value(item):
            next(tokens, None)
            continue
        if item == "-m" and index + 1 < len(command) and command[index + 1] == "pytest":
            return index + 2
        if Path(item).name in {"pytest", "py.test", "pytest.exe", "py.test.exe"}:
            return index + 1
    return None


def is_pytest_command(command: list[str]) -> bool:
    return _pytest_args_start(command) is not None


def pytest_args(command: list[str]) -> list[str]:
    start = _pytest_args_start(command)
    return command[start:] if start is not None else []


def parsed_pytest_args(command: list[str]) -> list[PytestArgument]:
    """Tokenize once for coverage, collection, deselection, and entrypoint guidance."""
    args = iter(pytest_args(command))
    parsed: list[PytestArgument] = []
    for token in args:
        if token == "--":
            parsed.append(PytestArgument("--", None, (token,)))
            parsed.extend(PytestArgument(None, value, (value,)) for value in args)
            break
        if not token.startswith("-"):
            parsed.append(PytestArgument(None, token, (token,)))
            continue
        option, separator, value = token.partition("=")
        tokens: tuple[str, ...] = (token,)
        if len(token) > 2 and token[:2] in PYTEST_OPTION_VALUE_FLAGS:
            option, value, separator = token[:2], token[2:].removeprefix("="), "attached"
        if option in PYTEST_OPTION_VALUE_FLAGS and not separator:
            next_value = next(args, None)
            value = next_value if next_value is not None else ""
            tokens = (token, value) if next_value is not None else (token,)
        if option.startswith("-") and set(option[1:]) in ({"q"}, {"v"}):
            option = option[:2]
        parsed.append(PytestArgument(option, value if separator or option in PYTEST_OPTION_VALUE_FLAGS else None, tokens))
    return parsed


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def classify_interpreter_path(vault: Path, executable: str) -> str:
    value = str(executable).strip()
    if not value:
        return "unknown"
    if value in {"python", "python3", "py"}:
        return "path_lookup"
    path = Path(value)
    if not path.is_absolute():
        if ".venv" in path.parts:
            return "repo_virtualenv"
        resolved = (vault / path).resolve()
        if _is_relative_to(resolved, vault.resolve()):
            return "repo_relative"
        return "relative_external"
    resolved = path.resolve()
    if _is_relative_to(resolved, vault.resolve()):
        return "repo_virtualenv" if ".venv" in resolved.parts else "repo_absolute"
    if ".venv" in resolved.parts or "venv" in resolved.parts:
        return "external_virtualenv"
    return "external_absolute"


def semantic_command(command: list[str]) -> list[str]:
    if len(command) < 2 or _pytest_args_start(command) == 1:
        return command
    return command[1:]


def collection_semantic_command(command: list[str]) -> list[str]:
    semantic = semantic_command(command)
    args = pytest_args(command)
    prefix = semantic[:len(semantic) - len(args)] if args else semantic
    return [*prefix, *(token for arg in parsed_pytest_args(command)
                       if arg.option not in PYTEST_JUNIT_OUTPUT_FLAGS for token in arg.tokens)]


def pytest_launcher(command: list[str]) -> list[str]:
    """Return a console entry point or Python and its options through -m pytest."""
    start = _pytest_args_start(command)
    if start == 1:
        return command[:1]
    if start is None or command[start - 2:start] != ["-m", "pytest"]:
        return []
    options = iter(command[1:start - 2])
    for arg in options:
        if _python_option_needs_value(arg):
            if next(options, None) is None:
                return []
        # Before a -W/-X operand, -c and -m consume the rest as code or a module.
        elif not arg.startswith("-") or arg in {"-", "--"} or re.match(r"^-[^-WX]*[cm]", arg):
            return []
    return command[:start]


class _PytestRuntime(NamedTuple):
    python_version: str
    pytest_version: str
    optimize: int | None
    autoload_disabled: bool
    disable_autoload_option: bool
    options_digest: str
    configured_args: tuple[str, ...] = ()
    cache_dependent_selection: bool = False
    junit_prefix: str = ""
    junit_legacy_bracket_paths: bool = False
    autoload_env: str = ""
    mixed_autoload: bool = False


class UnsupportedSessionProbe(ValueError):
    """An independent pytest session cannot safely verify these execution inputs."""


def _observe_pytest(
    vault: Path, launcher: list[str], args: list[str], mode: str, timeout_seconds: int,
    *, runner: Callable[..., TimedProcessResult] = run_with_timeout, **run_options: Any,
) -> tuple[TimedProcessResult, dict[str, Any]]:
    with tempfile.TemporaryDirectory() as temp:
        plugin = Path(temp) / "_llmwiki_evidence_observer.py"
        shutil.copyfile(Path(__file__).with_name("pytest_evidence_observer.py"), plugin)
        if mode != "runtime":
            plugin.with_suffix(".inputs.json").write_text(json.dumps(release_source_file_digests(vault, "conftest.py")), encoding="utf-8")
        env = {**os.environ, "LLMWIKI_PYTEST_OBSERVATION": mode}
        args = ["-p", plugin.stem, *args]
        if launcher[-2:] == ["-m", "pytest"]:
            # -I and -E ignore PYTHONPATH. Inject only the observer directory.
            # -m fixes its import root at startup; -c uses the live cwd ("").
            bootstrap = (
                "import os, sys\n"
                "if not sys.flags.safe_path:\n"
                "    sys.path[0] = os.getcwd()\n"
                "sys.path.insert(0, sys.argv.pop(1))\n"
            )
            if mode == "execution":
                bootstrap += "import runpy\nrunpy.run_module('pytest', run_name='__main__', alter_sys=True)"
            else:
                bootstrap += f"import pytest\nraise SystemExit(pytest.main(plugins=[{plugin.stem!r}]))"
            probe = [*launcher[:-2], "-c", bootstrap, temp, *args]
        else:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, (temp, env.get("PYTHONPATH"))))
            probe = [*launcher, *args]
            if mode != "execution":
                # Keep the console launcher's interpreter and flags. Bootstrap
                # through a private config, before its first configured -p hook.
                ini = Path(temp) / "pytest.ini"
                ini.write_text("[pytest]\n", encoding="utf-8")
                bootstrap_plugin = Path(temp) / "_llmwiki_probe_bootstrap.py"
                # A configured "--" can end option parsing even for the private
                # invocation. Give the original options only to the guarded parser.
                addopts = env.pop("PYTEST_ADDOPTS", None)
                restore = f"os.environ.setdefault('PYTEST_ADDOPTS', {addopts!r})\n" if addopts is not None else ""
                bootstrap_plugin.write_text(
                    f"import os, sys, pytest\n{restore}"
                    f"i = sys.argv.index({str(ini)!r}) - 1\n"
                    f"sys.argv[i:i + 4] = {args!r}\n"
                    f"raise SystemExit(pytest.main(plugins=[{plugin.stem!r}]))\n",
                    encoding="utf-8",
                )
                probe = [*launcher, "-c", str(ini), "-o", f"addopts=-p {bootstrap_plugin.stem}"]
        result = runner(probe, cwd=vault, env=env, timeout_seconds=timeout_seconds, **run_options)
        blocker = plugin.with_suffix(".blocked")
        if blocker.exists():
            raise UnsupportedSessionProbe(blocker.read_text(encoding="utf-8"))
        observation = plugin.with_suffix(".json")
        if result.timed_out or not observation.exists():
            return result, {}
        return result, json.loads(observation.read_text(encoding="utf-8"))


def ordered_nodeid_digest(nodeids: Sequence[str]) -> str:
    return hashlib.sha256("".join(f"{item}\n" for item in nodeids).encode()).hexdigest()


def outcome_marks_text(marks: dict[str, str]) -> str:
    return json.dumps(marks, sort_keys=True, separators=(",", ":"))


def outcome_marks_digest(marks: dict[str, str]) -> str | None:
    return hashlib.sha256(outcome_marks_text(marks).encode()).hexdigest() if marks else None


def recorded_collection_fingerprints(summary: dict[str, Any]) -> dict[str, str]:
    fingerprints = summary.get("input_fingerprints", {})
    return {key: fingerprints[key] for key in ("pytest_nodeids", "pytest_outcome_marks") if key in fingerprints}


@dataclass(frozen=True)
class CollectedInputs:
    plugins_digest: str
    files: dict[str, str]
    nodeids: list[str]
    configuration_changes: dict[str, str] | None = None
    # Only the real run supplies this independent check on the launcher probes.
    execution_environment: dict[str, Any] | None = field(default=None, compare=False)

    outcome_marks: dict[str, str] = field(default_factory=dict)
    junit_writer_prefix: str | None = field(default=None, compare=False)

    execution_blocker: str = field(default="", compare=False)

    @property
    def outcome_marks_sha256(self) -> str | None:
        return outcome_marks_digest(self.outcome_marks)

    def bind_environment(self, environment: dict[str, Any]) -> None:
        if (self.execution_environment is not None and environment.get("pytest_options_sha256")
                and self.execution_environment != environment):
            raise ValueError("actual pytest launcher differs from the observed execution environment")
        if self.plugins_digest:
            environment["collection_plugins_digest"] = self.plugins_digest
        if self.configuration_changes:
            changes = self.configuration_changes.copy()
            # Actual deselection describes scope, independent of the toolchain
            # shared by a full run and its explicitly selected subsets.
            for key in ("deselected", "worker_deselected"):
                if changes.pop(key, None):
                    environment["configured_selection"] = True
            if changes and (options := environment.get("pytest_options_sha256")):
                payload = json.dumps([options, changes], sort_keys=True)
                environment["pytest_options_sha256"] = hashlib.sha256(payload.encode()).hexdigest()
            if self.configuration_changes.keys() & {"selection", "worker_selection"}:
                environment["configured_selection"] = True

    @property
    def fingerprints(self) -> dict[str, str]:
        result = {"pytest_nodeids": ordered_nodeid_digest(self.nodeids)}
        if digest := self.outcome_marks_sha256:
            result["pytest_outcome_marks"] = digest
        return result

    @property
    def nodeids_sha256(self) -> str:
        return ordered_nodeid_digest(sorted(self.nodeids))

    @classmethod
    def from_observation(cls, observation: dict[str, Any], execution_environment: dict[str, Any] | None = None) -> CollectedInputs | None:
        if not observation:
            return None
        return cls(observation["collection_plugins_digest"], observation["target_files"], observation["nodeids"],
                   observation["configuration_changes"] or None, execution_environment,
                   observation["outcome_marks"], observation.get("junit_writer_prefix"), observation.get("execution_blocker", ""))


def execute_test_command(
    command: list[str], *, observe: bool, cwd: Path, timeout_seconds: int, runner: Callable[..., TimedProcessResult], **run_options: Any,
) -> tuple[TimedProcessResult, CollectedInputs | None]:
    launcher = pytest_launcher(command)
    if not observe or not launcher:
        return runner(command, cwd=cwd, timeout_seconds=timeout_seconds, **run_options), None
    result, observation = _observe_pytest(cwd, launcher, pytest_args(command), "execution", timeout_seconds, runner=runner, **run_options)
    if result.returncode == 0 and "collection_plugins_digest" not in observation:
        raise ValueError("pytest completed without a collection plugin observation")
    environment = None
    if observation:
        runtime = observation["runtime"]
        if runtime and all(runtime["workers"].values()):
            # A single summary cannot represent heterogeneous xdist workers.
            with suppress(ValueError):
                environment = _execution_environment(cwd, command, _observed_runtime(cwd, runtime))
        if environment is None:
            observation["configuration_changes"]["unverifiable"] = "cannot verify the executing pytest environment"
    return result, CollectedInputs.from_observation(observation, environment)


def probe_collected_inputs(vault: Path, command: list[str], timeout_seconds: int) -> CollectedInputs | None:
    result, observation = _observe_pytest(vault, pytest_launcher(command), pytest_args(command), "inputs", timeout_seconds)
    # Exit 5 is a completed collection with zero selected items.
    if result.returncode not in (0, 5) or "collection_plugins_digest" not in observation:
        return None
    return CollectedInputs.from_observation(observation)


def collect_pytest_ids(
    vault: Path, command: list[str], *, timeout_seconds: int,
) -> tuple[TimedProcessResult, CollectedInputs | None]:
    result, observation = _observe_pytest(vault, pytest_launcher(command), pytest_args(command),
                                          "collection", timeout_seconds)
    return result, CollectedInputs.from_observation(observation)


def _observed_runtime(vault: Path, observation: dict[str, Any]) -> _PytestRuntime:
    # Directory-scoped fixtures apply by node ancestry, independent
    # of whether the selector made pytest import them at startup.
    # Keep external/excluded conftests bound to the actual invocation.
    tree = release_source_file_digests(vault, "conftest.py")
    workers = observation.pop("workers", {})
    for process in [observation, *workers.values()]:
        scoped = process.pop("scoped_conftests")
        outside = {path: digest for path, digest in scoped.items() if tree.get(path) != digest}
        inputs = [process["options_digest"], tree, outside]
        process["options_digest"] = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    if workers:
        # The summary describes one execution environment. Refuse
        # heterogeneous workers or divergent selections we cannot represent.
        worker = next(iter(workers.values()))
        if any(other != worker for other in workers.values()) or any(
            observation[key] != worker[key] for key in ("selectors", "configured_args", "cache_dependent_selection")
        ):
            raise ValueError("xdist workers have incompatible execution environments")
        controller = [observation[key] for key in ("options_digest", "python_version", "pytest_version", "optimize", "autoload_disabled")]
        # Explicit targets are checked separately so verified subsets can
        # still be derived from a full-suite run under the same toolchain.
        binding = [controller, {key: value for key, value in worker.items() if key != "selectors"}]
        observation["options_digest"] = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
        if observation["autoload_disabled"] != worker["autoload_disabled"]:
            observation["mixed_autoload"] = True
            observation["autoload_disabled"] = False
        for key in ("python_version", "pytest_version", "optimize"):
            observation[key] = worker[key]
    observation["configured_args"] = tuple(observation["configured_args"])
    del observation["selectors"]
    return _PytestRuntime(**observation)


def _pytest_runtime(vault: Path, launcher: list[str], args: list[str], timeout_seconds: int) -> _PytestRuntime:
    if launcher:
        try:
            result, observation = _observe_pytest(vault, launcher, args, "runtime", timeout_seconds)
            if not result.returncode and observation:
                return _observed_runtime(vault, observation)
        except (OSError, ValueError):
            pass  # Unavailable launchers cannot authenticate past evidence.
    return _PytestRuntime("unavailable", "unavailable", None, False, False, "", autoload_env=os.getenv(PYTEST_PLUGIN_AUTOLOAD_ENV, ""))


def pytest_limits_collection(command: list[str]) -> bool:
    if not is_pytest_command(command):
        return True
    for arg in parsed_pytest_args(command):
        if arg.option is None or arg.option in PYTEST_COLLECTION_FILTER_FLAGS:
            return True
        if arg.option == "--":
            continue
        if arg.option in {"--collect-only", "--co", "-c", "--config-file", "--noconftest", "--confcutdir"}:
            return True
        if arg.option not in PYTEST_OPTION_VALUE_FLAGS | PYTEST_BOOLEAN_FLAGS:
            return True
        # The repository's cache isolation flag preserves default discovery.
        # Other blocked plugins may own collectors, including unittest cases.
        if arg.option == "-p" and str(arg.value).startswith("no:") and arg.value != "no:cacheprovider":
            return True
        if arg.option in {"-o", "--override-ini"}:
            key = str(arg.value).partition("=")[0]
            # Plugin-defined ini settings can also restrict discovery. Only
            # recognize overrides with known reporting-only behavior here.
            if key not in {"verbosity_assertions", "verbosity_test_cases", "junit_suite_name",
                           "junit_logging", "junit_log_passing_tests", "junit_duration_report", "junit_family"}:
                return True
    return False


def pytest_selection_identity(command: list[str]) -> str:
    """Keep ordered selectors and operands separately from outcome-affecting options."""
    return json.dumps([
        (arg.option, arg.value) for arg in parsed_pytest_args(command)
        if arg.option is None or arg.option in PYTEST_COLLECTION_FILTER_FLAGS
    ])


def _outcome_options(command: list[str]) -> list[str]:
    """Keep execution options and their operands in order for subset compatibility."""
    parsed = parsed_pytest_args(command)
    known = PYTEST_BOOLEAN_FLAGS | PYTEST_OPTION_VALUE_FLAGS | {"--"}
    if any(arg.option is not None and arg.option not in known for arg in parsed):
        # An unknown plugin option may consume the next token as its operand.
        return pytest_args(command)
    selection_and_output = {"-k", "-m", "--deselect", "--ignore", "--ignore-glob",
                            "--", "-q", "-v", "--quiet", "--verbose", *PYTEST_JUNIT_OUTPUT_FLAGS}
    retained: list[str] = []
    for arg in parsed:
        if arg.option is None:
            # @argfile can contain options as well as positional selectors.
            if arg.value and arg.value.startswith("@"):
                retained.append(arg.value)
        elif arg.option not in selection_and_output:
            retained.extend(arg.tokens)
    return retained


def _major_minor(version: str) -> str:
    parts = version.split(".")
    if len(parts) < 2:
        return version
    return f"{parts[0]}.{parts[1]}"


def _major_version(value: str) -> int | None:
    try:
        return int(value.split(".", 1)[0])
    except ValueError:
        return None


def _toolchain_contract(python_version: str, pytest_version: str) -> dict[str, Any]:
    python_supported = _major_minor(python_version) in SUPPORTED_PYTHON_MAJOR_MINOR
    pytest_major = _major_version(pytest_version)
    pytest_supported = pytest_major is not None and pytest_major >= MINIMUM_PYTEST_MAJOR
    status = "pass" if python_supported and pytest_supported else "unsupported"
    reason_parts: list[str] = []
    if not python_supported:
        reason_parts.append(
            f"python {_major_minor(python_version)} is outside supported set "
            f"{', '.join(SUPPORTED_PYTHON_MAJOR_MINOR)}"
        )
    if not pytest_supported:
        reason_parts.append(f"pytest {pytest_version} is below required major {MINIMUM_PYTEST_MAJOR}")
    return {
        "status": status,
        "python_supported": python_supported,
        "pytest_supported": pytest_supported,
        "supported_python_major_minor": list(SUPPORTED_PYTHON_MAJOR_MINOR),
        "minimum_pytest_major": MINIMUM_PYTEST_MAJOR,
        "release_evidence_effect": "eligible" if status == "pass" else "blocked_unsupported_toolchain",
        "reason": "; ".join(reason_parts) if reason_parts else "toolchain is eligible for release evidence",
    }


def observe_execution_inputs(
    vault: Path, command: list[str], *, timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
    collect_inputs: bool = False,
) -> tuple[dict[str, Any], CollectedInputs | None]:
    runtime = _pytest_runtime(vault, pytest_launcher(command), pytest_args(command), timeout_seconds)
    current = None
    if collect_inputs and runtime.options_digest:
        try:
            current = probe_collected_inputs(vault, command, timeout_seconds)
        except UnsupportedSessionProbe:
            current = None
        if current is None:
            runtime = runtime._replace(options_digest="")
    environment = _execution_environment(vault, command, runtime)
    if current is not None:
        current.bind_environment(environment)
    return environment, current


def _execution_environment(vault: Path, command: list[str], runtime: _PytestRuntime) -> dict[str, Any]:
    command_executable = str(command[0]) if command else ""
    options = pytest_launcher(command)[1:-2]
    options_hash = hashlib.sha256(json.dumps(options).encode()).hexdigest()
    outcome_settings = [runtime.options_digest, _outcome_options(command)]
    return {
        "python_version": runtime.python_version,
        "python_options_sha256": options_hash,
        "python_optimize": runtime.optimize,
        "pytest_options_sha256": hashlib.sha256(json.dumps(outcome_settings).encode()).hexdigest() if runtime.options_digest else None,
        "cache_dependent_selection": runtime.cache_dependent_selection,
        "junit_prefix": runtime.junit_prefix,
        "junit_legacy_bracket_paths": runtime.junit_legacy_bracket_paths,
        "configured_selection": pytest_limits_collection(["pytest", *runtime.configured_args]),
        "pytest_version": runtime.pytest_version,
        "plugin_autoload_policy": {
            "env_var": PYTEST_PLUGIN_AUTOLOAD_ENV,
            "value": runtime.autoload_env,
            "autoload_disabled": runtime.autoload_disabled,
            "disable_autoload_option": runtime.disable_autoload_option,
            "policy": "custom" if runtime.mixed_autoload else ("disabled" if runtime.autoload_disabled else "not_set"),
        },
        "interpreter_path_class": classify_interpreter_path(vault, command_executable),
        "toolchain_contract": _toolchain_contract(runtime.python_version, runtime.pytest_version),
    }


def build_execution_environment(
    vault: Path, command: list[str], *, timeout_seconds: int = DEFAULT_COLLECT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    environment, _ = observe_execution_inputs(vault, command, timeout_seconds=timeout_seconds)
    return environment


def tail_text(text: str, max_lines: int = TAIL_LINE_COUNT) -> str:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text
    return "\n".join(lines[-max_lines:])


def display_command(vault: Path, command: list[str]) -> str:
    return shlex.join([sanitize_report_text(vault, item) for item in command])


def semantic_command_text(vault: Path, command: list[str]) -> str:
    return shlex.join([sanitize_report_text(vault, item) for item in semantic_command(command)])


def collection_semantic_command_text(vault: Path, command: list[str]) -> str:
    return shlex.join(
        [sanitize_report_text(vault, item) for item in collection_semantic_command(command)]
    )


def toolchain_fingerprint(execution_environment: dict[str, Any]) -> str:
    python_version = str(execution_environment.get("python_version", "")).strip()
    pytest_version = str(execution_environment.get("pytest_version", "")).strip()
    plugin_policy = execution_environment.get("plugin_autoload_policy", {})
    if not isinstance(plugin_policy, dict):
        return "unavailable"
    autoload_disabled = bool(plugin_policy.get("autoload_disabled"))
    options_hash = execution_environment.get("python_options_sha256", "")
    optimize = execution_environment.get("python_optimize")
    pytest_options = execution_environment.get("pytest_options_sha256")
    if (not pytest_options or type(optimize) is not int or not options_hash or python_version in {"", "unavailable"}
            or pytest_version in {"", "unavailable"}):
        return "unavailable"
    raw = (f"pytest-launcher-v41|optimize={optimize}|python={python_version}|pytest={pytest_version}"
           f"|options={options_hash}|pytest_options={pytest_options}|plugin_autoload_disabled={autoload_disabled}"
           f"|legacy_bracket_paths={execution_environment.get('junit_legacy_bracket_paths')}"
           f"|junit_prefix={execution_environment.get('junit_prefix', '')}")
    if digest := execution_environment.get("collection_plugins_digest"):
        raw += f"|collection_plugins={digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def recorded_toolchain_fingerprint(summary: dict[str, Any]) -> str:
    stored = str(summary.get("toolchain_fingerprint", "")).strip()
    environment = summary.get("execution_environment")
    if not isinstance(environment, dict) or stored in {"", "unavailable"}:
        return ""
    if stored != toolchain_fingerprint(environment):
        return ""
    return stored


def recorded_release_toolchain_is_eligible(summary: dict[str, Any]) -> bool:
    """Validate the persisted toolchain evidence, not the current installation."""
    if not recorded_toolchain_fingerprint(summary):
        return False
    environment = summary["execution_environment"]
    contract = environment.get("toolchain_contract")
    if not isinstance(contract, dict):
        return False
    return (
        contract.get("status") == "pass"
        and contract.get("release_evidence_effect") == "eligible"
        and contract.get("python_supported") is True
        and contract.get("pytest_supported") is True
        and _toolchain_contract(
            str(environment.get("python_version", "")).strip(),
            str(environment.get("pytest_version", "")).strip(),
        )["status"] == "pass"
    )


def parse_pytest_counts(*streams: str) -> dict[str, int]:
    counts = {
        "passed": 0,
        "failed": 0,
        "errors": 0,
        "skipped": 0,
        "xfailed": 0,
        "xpassed": 0,
        "warnings": 0,
        "subtests_passed": 0,
    }
    text = "\n".join(streams)
    for match in PYTEST_COUNT_RE.finditer(text):
        label = match.group("label")
        if match.group("subtest_label") in {"subtest", "subtests"} and label == "passed":
            normalized = "subtests_passed"
        else:
            normalized = {
                "error": "errors",
                "warning": "warnings",
            }.get(label, label)
        counts[normalized] = max(counts[normalized], int(match.group("count")))
    return counts


def classify_status(result: TimedProcessResult, counts: dict[str, int]) -> str:
    if result.timed_out:
        return "timeout"
    if result.returncode in {130, -2}:
        return "interrupted"
    if result.returncode == 0:
        return "pass"
    if counts["passed"] > 0 and (counts["failed"] > 0 or counts["errors"] > 0):
        return "partial-pass"
    return "fail"
