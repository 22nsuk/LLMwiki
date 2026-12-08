"""Private pytest plugin run inside the selected launcher by the evidence reporter."""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.metadata as metadata
import json
import os
import pkgutil
import platform
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec
from pathlib import Path
from types import FrameType, FunctionType, MethodType, ModuleType
from typing import TYPE_CHECKING, Any, NoReturn, TypeVar
from urllib.parse import urlsplit
from urllib.request import url2pathname

import pytest
from _pytest import logging as pytest_logging
from _pytest.compat import get_real_func
from _pytest.doctest import DoctestItem
from _pytest.junitxml import mangle_test_address, xml_key
from _pytest.main import pytest_ignore_collect as _default_ignore, wrap_session
from _pytest.python import get_direct_param_fixture_func
from _pytest.unittest import TestCaseFunction

if TYPE_CHECKING:
    from execnet import XSpec
    from pluggy import HookImpl
    from xdist.scheduler import LoadScheduling
    from xdist.workermanage import WorkerController


_FRAMEWORK_MODULES = {"_pytest", "xdist", "__channelexec__", __name__}
_MODE = os.environ.get("LLMWIKI_PYTEST_OBSERVATION")
# Snapshot the launcher's effective search order before target-specific conftests
# and test modules add their directories. Python has already applied -E/-I.
_launcher_path = pytest.StashKey[tuple[Path, ...]]()


def _write_observation(**fields: object) -> None:
    Path(__file__).with_suffix(".json").write_text(json.dumps(fields), encoding="utf-8")


def _argument_file_inputs(args: list[str]) -> list[list[str]]:
    # pytest uses argparse's native @file expansion (one argument per line).
    # Use the launcher's reader so nested files and their encoding match pytest.
    references = [arg for arg in args if arg.startswith("@")]
    if not references or pytest.version_tuple < (8, 2):
        return []
    reader = argparse.ArgumentParser(fromfile_prefix_chars="@")
    return [reader._read_args_from_files([reference]) for reference in references]


def _path_identity(path: Path, invocation_dir: Path) -> str:
    # Keep worktrees portable while distinguishing roots outside the vault.
    return path.relative_to(invocation_dir).as_posix() if path.is_relative_to(invocation_dir) else path.as_posix()


_CODE_SUFFIXES = (".py", ".pyc", *EXTENSION_SUFFIXES)


def _block_probe(reason: str) -> NoReturn:
    Path(__file__).with_suffix(".blocked").write_text(reason, encoding="utf-8")
    raise pytest.UsageError(reason)


def _guard_import_outputs(event: str, args: tuple[Any, ...]) -> None:
    # Module initialization precedes pluggy registration. Reject common audited
    # external side effects before inspecting hooks. This is not a sandbox.
    if event == "open":
        if not args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            return
        effect = "file mutation"
    elif event in {"os.remove", "os.rename", "os.truncate", "os.rmdir", "os.mkdir",
                   "os.link", "os.symlink", "os.chmod", "os.chown", "os.utime",
                   "os.setxattr", "os.removexattr"}:
        effect = "file mutation"
    elif event in {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
                   "os.spawn", "os.fork", "os.forkpty"}:
        effect = "process launch"
    elif event in {"socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg",
                   "socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr",
                   "socket.getnameinfo"}:
        effect = "network operation"
    else:
        return

    frame: FrameType | None = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        module = frame.f_globals.get("__name__", "")
        # Stop at the loader itself (e.g. a bytecode-cache write), the
        # enclosing pytest invocation, or our own refusal marker.
        if module == __name__ or (module == "_pytest.config" and code.co_name == "main"):
            return
        if code.co_name == "exec_module" and module in {"_frozen_importlib_external", "importlib._bootstrap_external",
                                                        "_pytest.assertion.rewrite"}:
            return
        if code.co_name == "<module>" and frame.f_globals.get("__spec__") is not None:
            _block_probe(f"independent collection cannot replay a {effect} while importing {module}")
        frame = frame.f_back


def _package_hashes(roots: Sequence[str]) -> dict[str, str]:
    hashes = {}
    for index, root in enumerate(map(Path, roots)):
        if not root.is_dir():
            # A namespace can span both directories and portions of archives.
            archive = getattr(pkgutil.get_importer(str(root)), "archive", None)
            if not archive:
                raise OSError(f"cannot fingerprint plugin package root {root}")
            with Path(archive).open("rb") as stream:
                hashes[f"{index}/<archive>"] = hashlib.file_digest(stream, "sha256").hexdigest()
            continue
        # Bind logical import paths, including aliases, but read each directory
        # once. A link back to an ancestor is just another alias.
        seen: dict[Path, str] = {}
        pending = [root]
        while pending:
            directory = pending.pop()
            relative = directory.relative_to(root)
            resolved = directory.resolve(strict=True)
            if resolved in seen:
                hashes[f"{index}/{relative.as_posix()}/"] = seen[resolved]
                continue
            seen[resolved] = relative.as_posix()
            for path in sorted(directory.iterdir()):
                if path.is_dir():
                    if path.name != "__pycache__":
                        pending.append(path)
                elif path.name.endswith(_CODE_SUFFIXES) and path.is_file():
                    hashes[f"{index}/{path.relative_to(root).as_posix()}"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _editable_source_hashes(dist: metadata.Distribution) -> dict[str, str]:
    # Editable RECORDs describe the import shim. Resolve top-level imports
    # through the launcher's finders without importing the helper modules.
    names = (dist.read_text("top_level.txt") or "").split()
    if not names:
        raise ValueError("missing top_level.txt")
    hashes = {}
    for name in names:
        spec = find_spec(name) if name.isidentifier() else None
        key = f"{dist.name}:{name}"
        if spec and spec.submodule_search_locations is not None:
            for path, digest in _package_hashes(spec.submodule_search_locations).items():
                hashes[f"{key}/{path}"] = digest
        elif spec and spec.origin and Path(spec.origin).is_file():
            hashes[key] = hashlib.sha256(Path(spec.origin).read_bytes()).hexdigest()
        else:
            raise ValueError(f"unresolved top-level import {name}")
    return hashes


def _plugin_code_digest(module: ModuleType, distributions: Sequence[metadata.Distribution]) -> str:
    # Editable distributions may omit the source from RECORD. Include helpers
    # that fixtures import during execution.
    package = module
    while "." in package.__name__:
        parent = sys.modules[package.__name__.rpartition(".")[0]]
        if not getattr(parent, "__file__", None):
            # A module directly under a namespace can import siblings from any
            # namespace portion. Regular packages already have their own root.
            if not hasattr(package, "__path__"):
                package = parent
            break
        package = parent
    hashes = _package_hashes(getattr(package, "__path__", ()))
    # A distribution can install several top-level modules/packages. RECORD
    # establishes ownership; hash the installed bytes, including local edits.
    for dist in distributions:
        direct_url = json.loads(dist.read_text("direct_url.json") or "{}")
        if direct_url.get("dir_info", {}).get("editable"):
            try:
                hashes.update(_editable_source_hashes(dist))
            except (ImportError, OSError, ValueError):
                # Execution still owns its real outcome. An independent probe
                # cannot certify it until all editable sources are identifiable.
                if _MODE != "execution":
                    _block_probe(f"cannot identify editable plugin sources for {dist.name}")
        for member in dist.files or ():
            if "__pycache__" not in member.parts and member.name.endswith(_CODE_SUFFIXES):
                hashes[f"{dist.name}:{member}"] = hashlib.sha256(member.read_binary()).hexdigest()
    entry_file = getattr(module.__loader__, "archive", None) or module.__file__
    if entry_file:
        with Path(entry_file).open("rb") as stream:
            hashes["<entry>"] = hashlib.file_digest(stream, "sha256").hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def _unmapped_editable_roots() -> list[tuple[Path, metadata.Distribution]]:
    # Some editable backends omit top_level.txt as well as source files in
    # RECORD. packages_distributions() then cannot map an explicit -p import.
    roots = []
    for dist in metadata.distributions():
        direct_url = json.loads(dist.read_text("direct_url.json") or "{}")
        if direct_url.get("dir_info", {}).get("editable") and not dist.read_text("top_level.txt"):
            uri = urlsplit(direct_url["url"])
            if uri.scheme == "file":
                path = url2pathname(("//" + uri.netloc if uri.netloc else "") + uri.path)
                roots.append((Path(path).resolve(), dist))
    return roots


def _source_file_digest(path: Path, files: dict[Path, str]) -> str:
    if path not in files:
        files[path] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files[path]


def _function_inputs(
    func: FunctionType, files: dict[Path, str], containers: dict[int, tuple[int, Any]],
    *, wrapped: FunctionType | None = None,
) -> tuple:
    code = func.__code__
    digest = _source_file_digest(Path(code.co_filename), files)
    captures = tuple(cell.cell_contents for cell in func.__closure__ or ())
    if wrapped is not None:
        # The next function in the wrapper chain is fingerprinted separately.
        # Only this exact callable reference is allowed; other opaque captures
        # still require a fresh execution.
        captures = tuple((True, None) if value is wrapped else (False, value) for value in captures)
    state = (func.__defaults__, func.__kwdefaults__, captures)
    return digest, _parameter_value(state, containers)


def _registered_hook_sources(
    manager: pytest.PytestPluginManager, plugin: object, files: dict[Path, str],
) -> list[tuple]:
    # A module or conftest may re-export a hook from outside its package.
    # Follow pluggy's registration, including specname aliases and bound methods.
    bindings: list[tuple] = []
    for caller in sorted(set(manager.get_hookcallers(plugin) or ()), key=lambda hook: hook.name):
        for impl in caller.get_hookimpls():
            if impl.plugin is not plugin:
                continue
            func = impl.function
            try:
                if not isinstance(func, FunctionType):
                    raise ValueError("opaque hook callable")
                inputs = _function_inputs(func, files, {})
            except (OSError, ValueError, RecursionError):
                if _MODE != "execution":
                    _block_probe(f"cannot fingerprint the implementation of {caller.name}")
                # The probe refuses this configuration. Keep the actual pytest run usable.
                bindings.append((caller.name, "unverifiable"))
            else:
                code = func.__code__
                bindings.append((caller.name, func.__module__, code.co_qualname, code.co_firstlineno, inputs))
    return bindings


def _plugin_inputs(
    manager: pytest.PytestPluginManager, invocation_dir: Path, *, exclude: dict[str, object] | None = None,
) -> tuple[list[tuple], dict[str, str]]:
    # Pluggy records distribution metadata only for entry-point loading. The
    # same installed plugin may instead be imported by module name with -p.
    entry_points = dict(manager.list_plugin_distinfo())
    owners: Mapping[str, list[str]] | None = None
    unmapped: list[tuple[Path, metadata.Distribution]] | None = None
    inputs: list[tuple] = []
    hook_files: dict[Path, str] = {}
    scoped_conftests: dict[str, str] = {}
    for name, plugin in manager.list_name_plugin():
        if exclude is not None and exclude.get(name) is plugin:
            continue
        if isinstance(plugin, ModuleType) and plugin in manager._conftest_plugins:
            path = Path(name)
            identity = _path_identity(path, invocation_dir)
            digest = _source_file_digest(path, hook_files)
            if hooks := _registered_hook_sources(manager, plugin, hook_files):
                # Hooks can act globally or only when registered before startup.
                inputs.append(("conftest", identity, digest, hooks))
            else:
                scoped_conftests[identity] = digest
            continue
        if plugin is None:  # A name blocked with -p no:NAME.
            continue
        if isinstance(plugin, ModuleType):
            module = plugin
            identity = module.__name__
        else:
            plugin_type = plugin if isinstance(plugin, type) else type(plugin)
            if plugin_type.__module__.partition(".")[0] in _FRAMEWORK_MODULES:
                # Transient framework objects are covered by pytest/xdist themselves.
                continue
            module = sys.modules[plugin_type.__module__]
            identity = f"{module.__name__}.{plugin_type.__qualname__}"
            if name == str(id(plugin)):
                name = identity  # Pluggy's default object name is process-local.
        if module.__name__ == __name__ or module.__name__.partition(".")[0] == "_pytest":
            continue
        if plugin in entry_points:
            distributions = [entry_points[plugin]]
        else:
            if owners is None:
                owners = metadata.packages_distributions()
            packages = sorted(owners.get(module.__name__.partition(".")[0], []))
            distributions = [metadata.distribution(package) for package in packages]
            if not distributions and module.__file__:
                if unmapped is None:
                    unmapped = _unmapped_editable_roots()
                source = Path(module.__file__).resolve()
                distributions = [dist for root, dist in unmapped if source.is_relative_to(root)]
        versions = [(dist.name, dist.version) for dist in distributions]
        inputs.append((name, identity, versions, _plugin_code_digest(module, distributions),
                       _registered_hook_sources(manager, plugin, hook_files)))
    return inputs, scoped_conftests


_effective_args = pytest.StashKey[list[str]]()
_debug_redirect = f"--debug={os.devnull}"


def _runtime_inputs(config: pytest.Config) -> dict[str, Any]:
    options = config.option
    args = [arg for arg in config.stash[_effective_args] if arg is not _debug_redirect]
    invocation = config.invocation_params.args
    # Startup hooks can insert arguments on either side of the explicit CLI.
    # If they rewrite the CLI itself, bind the complete effective argument list.
    configured_before = args
    configured_after: list[str] = []
    for index in range(len(args) - len(invocation) + 1):
        if tuple(args[index:index + len(invocation)]) == invocation:
            configured_before = args[:index]
            configured_after = args[index + len(invocation):]
            break
    option = getattr(config.known_args_namespace, "disable_plugin_autoload", False)
    autoload_env = os.getenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "")
    config_file = config.inipath
    # A selector path can cause pytest to discover a different config file.
    config_digest = hashlib.sha256(config_file.read_bytes()).hexdigest() if config_file else None
    invocation_dir = config.invocation_params.dir
    plugins, scoped_conftests = _plugin_inputs(config.pluginmanager, invocation_dir)
    # execnet starts a separate Python command. Bind the worker's actual
    # interpreter options, including flags supplied by an executable wrapper.
    worker_argv = sys.orig_argv[1:] if hasattr(config, "workerinput") else []
    # Selection, output paths and verbosity can differ between a full run, its
    # manifest and a derived subset. xdist also assigns a private worker basetemp.
    # Other initial values, including plugin defaults, can determine test outcomes.
    parsed = _collection_settings(config)
    for key in ("args", "option.file_or_dir", "option.keyword", "option.markexpr", "option.deselect",
                "option.ignore", "option.ignore_glob", "option.collectonly", "option.xmlpath",
                "option.quiet", "option.verbose", "option.basetemp", "option.debug"):
        parsed.pop(key, None)
    search_path = [_path_identity(invocation_dir / entry, invocation_dir) for entry in config.stash[_launcher_path]]
    settings = [parsed, search_path, tuple(sys.flags), sys.dont_write_bytecode, sys._xoptions, worker_argv, sys.warnoptions,
                None if sys.flags.ignore_environment else os.getenv("PYTHONHASHSEED") or "random",
                configured_before, configured_after, os.getenv("PYTEST_ADDOPTS", ""), os.getenv("PYTEST_PLUGINS", ""),
                config_digest, _path_identity(config_file, invocation_dir) if config_file else None,
                _path_identity(config.rootpath, invocation_dir),
                plugins, _argument_file_inputs(args), os.getenv("LLMWIKI_HYPOTHESIS_MAX_EXAMPLES")]
    return {
        "python_version": platform.python_version(),
        "pytest_version": pytest.__version__,
        "optimize": sys.flags.optimize,
        "autoload_disabled": bool(autoload_env or option),
        "autoload_env": autoload_env,
        "disable_autoload_option": option,
        "options_digest": hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest(),
        "cache_dependent_selection": any(getattr(options, key, False)
                                      for key in ("lf", "failedfirst", "newfirst", "stepwise", "stepwise_skip", "stepwise_reset")),
        "selectors": options.file_or_dir,
        "scoped_conftests": scoped_conftests,
        "configured_args": configured_before + configured_after,
        "junit_prefix": getattr(options, "junitprefix", None) or "",
        "junit_legacy_bracket_paths": len(mangle_test_address("[dir]/test_a.py::test_a")) == 1,
    }


def _snapshot_cache(cache: Path, snapshot: Path) -> None:
    def copy_entry(path: Path, destination: Path, ancestors: dict[Path, Path]) -> None:
        if path.is_dir():
            target = path.resolve(strict=True)
            if target in ancestors:
                destination.symlink_to(ancestors[target], target_is_directory=True)
                return
            destination.mkdir(parents=True)
            parents = {**ancestors, target: destination}
            for entry in path.iterdir():
                copy_entry(entry, destination / entry.name, parents)
            shutil.copystat(path, destination)
        elif path.is_symlink() and not path.exists():
            # Keep writes through dangling links inside the private copy.
            target = path.resolve()
            if target.is_relative_to(cache):
                private_target = snapshot / target.relative_to(cache)
            else:
                missing = snapshot.parent / "missing-targets"
                missing.mkdir(exist_ok=True)
                private_target = missing / hashlib.sha256(os.fsencode(target)).hexdigest()
            destination.symlink_to(private_target)
        else:
            shutil.copy2(path, destination)

    # Cache.get/set and Cache.mkdir own these two directories.
    try:
        for prefix in ("v", "d"):
            if (cache / prefix).is_dir():
                copy_entry(cache / prefix, snapshot / prefix, {cache: snapshot})
    except (OSError, RuntimeError) as exc:
        _block_probe(f"cannot snapshot pytest cache: {exc}")


def _probe_safe_hook(impl: HookImpl) -> bool:
    module = impl.function.__module__.partition(".")[0]
    return module in _FRAMEWORK_MODULES or module == "_hypothesis_pytestplugin" or getattr(impl.function, "llmwiki_probe_safe", False)


def _check_probe_hooks(name: str, methods: Sequence[HookImpl]) -> None:
    if not all(_probe_safe_hook(impl) for impl in methods):
        _block_probe(f"independent collection cannot replay an unverified {name} hook")


class _ProbeLoggingPlugin(pytest_logging.LoggingPlugin):
    """Keep pytest logging available to collection without touching run-owned files."""

    def __init__(self, config: pytest.Config) -> None:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(config.option, "log_file", os.devnull)
            super().__init__(config)

    def set_log_path(self, fname: str) -> None:
        # A later hook can redirect the handler after construction.
        pass


def _probe_dispatch_methods(name: str, methods: Sequence[HookImpl]) -> Sequence[HookImpl]:
    if name in {"pytest_runtestloop", "pytest_sessionfinish", "pytest_terminal_summary", "pytest_unconfigure"}:
        # Only the real run owns third-party reporting and cleanup.
        methods = [impl for impl in methods if impl.function.__module__.partition(".")[0] in _FRAMEWORK_MODULES]
    elif name == "pytest_sessionstart" and _MODE == "runtime":
        methods = [impl for impl in methods if _probe_safe_hook(impl)]
    else:
        # Check the entire call before any wrapper runs. This applies equally
        # to built-in hook specifications and new ones registered by a plugin.
        _check_probe_hooks(name, methods)
    if name in {"pytest_configure", "pytest_terminal_summary", "pytest_unconfigure"}:
        # Configuration hooks may enable writers after CLI parsing.
        methods = [impl for impl in methods if impl.function.__module__ not in {"_pytest.pastebin", "_pytest.junitxml"}]
    return methods


def _install_observer_dispatch(manager: pytest.PytestPluginManager) -> None:
    # Keep collection hooks and their registration intact. Only the execution
    # owns result reporting. Filter at dispatch so late plugins, specname aliases
    # and wrappers follow the same rule. execnet loads xdist.remote as __channelexec__.
    dispatch = manager._inner_hookexec

    def observe_dispatch(name: str, methods: Sequence[HookImpl], kwargs: Mapping[str, Any], firstresult: bool) -> Any:
        if _MODE != "execution":
            methods = _probe_dispatch_methods(name, methods)
        if name == "pytest_cmdline_main" and _MODE != "runtime":
            config = kwargs["config"]
            if _MODE != "execution":
                _isolate_outputs(config)
            config.stash[_release_conftests] = json.loads(Path(__file__).with_suffix(".inputs.json").read_bytes())
            config.stash[_startup_plugins] = dict(manager.list_name_plugin())
            config.stash[_parsed_settings] = _collection_settings(config)
        return dispatch(name, methods, kwargs, firstresult)

    manager._inner_hookexec = observe_dispatch


def _isolate_outputs(config: pytest.Config) -> None:
    _check_probe_hooks("pytest_configure", config.hook.pytest_configure.get_hookimpls())
    patch = pytest.MonkeyPatch()
    patch.setattr(pytest_logging, "LoggingPlugin", _ProbeLoggingPlugin)
    config.add_cleanup(patch.undo)
    private = Path(__file__).parent / str(os.getpid())
    private.mkdir(exist_ok=True)
    config.option.basetemp = str(private / "basetemp")
    if config.pluginmanager.hasplugin("cacheprovider"):
        cache = pytest.Cache.cache_dir_from_config(config, _ispytest=True)
        snapshot = private / "cache"
        if not config.option.cacheclear:
            _snapshot_cache(cache.resolve(), snapshot)
        config._inicache["cache_dir"] = str(snapshot)


_SELECTION_SETTINGS = {
    "args", "option.keyword", "option.markexpr", "option.deselect", "option.ignore", "option.ignore_glob",
    "ini.testpaths", "ini.norecursedirs", "ini.collect_imported_tests", "ini.python_files", "ini.python_classes", "ini.python_functions",
}


def _collection_settings(config: pytest.Config) -> dict[str, str]:
    # Reading through a private cache preserves lazy getini() in the real run.
    snapshot = copy.copy(config)
    snapshot._inicache = config._inicache.copy()
    values = {"args": config.args, "known.pythonwarnings": config.known_args_namespace.pythonwarnings}
    values.update((f"option.{key}", value) for key, value in vars(config.option).items())
    def path_value(value: os.PathLike[str]) -> dict[str, str]:
        path = Path(value)
        return {"absolute_path" if path.is_absolute() else "relative_path": _path_identity(path, config.invocation_params.dir)}

    try:
        values.update((f"ini.{key}", snapshot.getini(key)) for key in config._parser._inidict)
        return {key: json.dumps(value, sort_keys=True, default=path_value) for key, value in values.items()}
    except (ValueError, TypeError, pytest.UsageError):
        # A plugin may declare an opaque default or an unused invalid option.
        # Execution can still report its actual outcome.
        reason = "cannot fingerprint effective pytest configuration"
        if _MODE != "execution":
            _block_probe(reason)
        return {"unverifiable": reason}


def _configuration_changes(config: pytest.Config, phase: str) -> dict[str, str]:
    initial = config.stash[_parsed_settings]
    current = _collection_settings(config)
    if "unverifiable" in initial or "unverifiable" in current:
        return initial if "unverifiable" in initial else current
    # Bind only mutations, keeping ordinary selectors out of the toolchain
    # shared by full-suite evidence and its derived subsets.
    changes = {key: current.get(key, "<removed>") for key in initial.keys() | current.keys()
               if current.get(key) != initial.get(key)}
    if not changes:
        return {}
    # Keep plugin option values private and retain both observations even if a
    # collection hook rewrites a setting that setup already consumed.
    digest = hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()
    result = {phase: digest}
    if changes.keys() & _SELECTION_SETTINGS:
        result["selection"] = "changed"
    return result


_parsed_settings = pytest.StashKey[dict[str, str]]()
_applied_settings = pytest.StashKey[dict[str, str]]()
_worker_settings = pytest.StashKey[dict[str, str]]()
_collection_digest = pytest.StashKey[str]()
_fixture_plan = pytest.StashKey[frozenset[str]]()
_outcome_marks = pytest.StashKey[dict[str, str]]()
_target_files = pytest.StashKey[dict[str, str]]()
_collected_ids = pytest.StashKey[list[str]]()
_release_conftests = pytest.StashKey[dict[str, str]]()
_startup_plugins = pytest.StashKey[dict[str, object]]()
_execution_blocker = pytest.StashKey[str]()
_execution_runtime = pytest.StashKey[dict[str, Any]]()
_worker_inputs = pytest.StashKey[dict[str, dict[str, Any]]]()


# This plugin also runs inside supported Python 3.11 pytest launchers.
_T = TypeVar("_T")


def _record_worker_collection(config: pytest.Config, key: pytest.StashKey[_T], value: _T, label: str) -> None:  # noqa: UP047
    if value != config.stash.setdefault(key, value):
        reason = f"workers disagree on {label} during collection"
        if _MODE != "execution":
            _block_probe(reason)
        # xdist owns the exit status. Worker disagreement only limits certification.
        config.stash[_execution_blocker] = reason


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node: WorkerController, ids: list[str]) -> None:
    if _MODE != "runtime":
        _record_worker_collection(node.config, _collected_ids, ids, "node IDs")


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: WorkerController, error: object) -> None:
    if _MODE != "runtime" and not error:
        if blocker := node.workeroutput.get("execution_blocker"):
            node.config.stash[_execution_blocker] = blocker
        output = node.workeroutput
        _record_worker_collection(node.config, _worker_settings, output["configuration_changes"], "pytest settings")
        _record_worker_collection(node.config, _outcome_marks, output["outcome_marks"], "parameters or outcome marks")
        _record_worker_collection(node.config, _target_files, output["evidence_target_files"], "test files")
        _record_worker_collection(node.config, _collection_digest, output["collection_plugins_digest"], "registered plugins")
    if _worker_inputs in node.config.stash:
        if _MODE == "execution" and error:
            # Preserve xdist's crash/restart policy. Evidence needs an observation
            # from every worker that participated, including a replaced worker.
            node.config.stash[_worker_inputs][node.gateway.id] = {}
            return
        if error or (_MODE == "runtime" and node.workeroutput.get("exitstatus") != 0):
            raise pytest.UsageError("xdist worker did not complete its runtime observation")
        node.config.stash[_worker_inputs][node.gateway.id] = node.workeroutput["evidence_runtime"]


def _worker_lifecycle(config: pytest.Config, session: pytest.Session) -> int:
    # xdist owns startup, transport and shutdown; the runtime probe assigns no items.
    config.hook.pytest_runtestloop(session=session)
    return 0


@contextmanager
def _observe_collection_selection(config: pytest.Config, changes: dict[str, str]) -> Iterator[None]:
    """Own the temporary pytest/pluggy dispatch override for collection."""
    manager = config.pluginmanager
    dispatch = manager._inner_hookexec

    # Ask this pytest version for its normal exclusions without project-level
    # collect_ignore and collect_ignore_glob. The real dispatch uses the live config.
    defaults = copy.copy(config)

    def observe(name: str, methods: Sequence[HookImpl], kwargs: Mapping[str, Any], firstresult: bool) -> Any:
        if name == "pytest_deselected" and kwargs["items"]:
            changes["deselected"] = "true"
        # A hook may remove items without notifying pytest_deselected. Compare
        # identities, not order or length, so reordering is not a deselection
        # and replacing an item cannot hide the removal.
        before = tuple(kwargs["items"]) if name == "pytest_collection_modifyitems" else ()
        result = dispatch(name, methods, kwargs, firstresult)
        if before and not {id(item) for item in before}.issubset(
            id(item) for item in kwargs["session"].items
        ):
            changes["deselected"] = "true"
        # Observe the decision after all wrappers, including path-scoped conftests.
        # Pytest's normal exclusions (e.g. virtualenvs) still allow a full suite.
        if (name == "pytest_ignore_collect" and result and "selection" not in changes
                and not _default_ignore(kwargs["collection_path"], defaults)):
            changes["selection"] = "changed"
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(defaults, "_getconftest_pathlist", lambda *args, **kwargs: None)
        patch.setattr(manager, "_inner_hookexec", observe)
        yield


def _record_fixture_plan(item: pytest.Item, fixtures: Sequence[str]) -> None:
    item.stash[_fixture_plan] = frozenset(fixtures)


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection(session: pytest.Session) -> Iterator[None]:
    config = session.config
    if _parsed_settings not in config.stash:
        yield
        return
    changes = _configuration_changes(config, "before_collection")
    with _observe_collection_selection(config, changes):
        yield
    # Include late conftests before tests or teardown can reset the settings.
    changes.update(_configuration_changes(config, "after_collection"))
    if config.pluginmanager.hasplugin("dsession"):
        # xdist skips collection_finish on the controller. Its plugins can still
        # determine the outcome independently of the workers.
        controller_plugins = _collection_plugins_digest(config)
        if controller_plugins:
            changes["controller_plugins"] = controller_plugins
    else:
        try:
            marks = _CollectionItemEvidence(
                config.stash.setdefault(_target_files, {}),
                record_fixture_plan=_record_fixture_plan if _MODE == "execution" else None,
            ).collect(session.items)
        except ValueError as exc:
            if _MODE != "execution":
                _block_probe(str(exc))
            changes["unverifiable"] = str(exc)
            marks = {}
        config.stash[_outcome_marks] = marks
        if hasattr(config, "workerinput"):
            config.workeroutput["outcome_marks"] = marks
            config.workeroutput["evidence_target_files"] = config.stash[_target_files]
    config.stash[_applied_settings] = changes
    if hasattr(config, "workerinput"):
        config.workeroutput["configuration_changes"] = changes


def _parameter_value(value: Any, containers: dict[int, tuple[int, Any]]) -> Any:
    # Inspect only plain data. Calling user serialization or repr during
    # collection could run test code or persist process-specific identities.
    kind = type(value)
    if value is None or kind in (bool, int, str):
        return value
    if kind is float:
        return ["float", value.hex()]
    if kind is bytes:
        return ["bytes", value.hex()]
    if kind not in (dict, list, tuple):
        raise ValueError("opaque pytest parameter")
    # Bind shared containers once, including cycles, without expanding aliases.
    if id(value) in containers:
        return ["ref", containers[id(value)][0]]
    containers[id(value)] = (len(containers), value)
    if kind is dict:
        # The order and types of mapping keys are visible to the test.
        return ["dict", [(_parameter_value(k, containers), _parameter_value(v, containers)) for k, v in value.items()]]
    return [kind.__name__, [_parameter_value(element, containers) for element in value]]


def _fixture_binding(
    definition: Any, invocation_dir: Path, files: dict[Path, str], containers: dict[int, tuple[int, Any]],
) -> tuple:
    func = definition.func
    # Bound methods depend on receiver state that the function cannot describe.
    if not isinstance(func, FunctionType):
        raise ValueError("opaque fixture callable")
    code = func.__code__
    origin = _path_identity(Path(code.co_filename), invocation_dir)
    # Pytest synthesizes xunit fixtures from the already-bound class and module.
    # User fixture factories can select different values at the same source line.
    captures = None
    digest = None
    if (func.__module__ or "").partition(".")[0] != "_pytest":
        digest, captures = _function_inputs(func, files, containers)
    return definition.scope, func.__module__, func.__qualname__, origin, code.co_firstlineno, digest, captures


def _item_fixture_inputs(item: pytest.Item) -> tuple[Sequence[str], Mapping[str, Sequence[Any]]]:
    """Read the pytest-specific fixture plan without changing its setup order."""
    fixtures = getattr(item, "fixturenames", ())
    fixture_info = getattr(item, "_fixtureinfo", None)
    definitions = getattr(fixture_info, "name2fixturedefs", {})
    if isinstance(item, DoctestItem) and "doctest_namespace" not in fixtures:
        # DoctestItem.setup always requests this fixture, including local overrides.
        # Resolve its dependencies without changing pytest's actual setup order.
        extra, defs = item.session._fixturemanager.getfixtureclosure(item, ("doctest_namespace",), set())
        fixtures = [*fixtures, *(name for name in extra if name not in fixtures)]
        definitions = {**defs, **definitions}
    return fixtures, definitions


class _CollectionItemEvidence:
    """One collection's fingerprints and shared-container identities.

    The hook layer supplies the target inventory and optional execution-only
    fixture-plan recorder. No mode, worker, or session stash is owned here.
    """

    def __init__(
        self, target_files: dict[str, str], *,
        record_fixture_plan: Callable[[pytest.Item, Sequence[str]], None] | None,
    ) -> None:
        self._target_files = target_files
        self._record_fixture_plan = record_fixture_plan
        self._source_files: dict[Path, str] = {}
        self._owners: dict[int, list[tuple[str, int]]] = {}

    def collect(self, items: Sequence[pytest.Item]) -> dict[str, str]:
        marks: dict[str, str] = {}
        for item in items:
            if item.nodeid in marks:
                raise ValueError(f"cannot distinguish duplicate pytest node ID: {item.nodeid}")
            marked = self._item_evidence(item)
            if marked is None:
                raise ValueError("cannot fingerprint collected pytest test, parameters or outcome marks")
            marks[item.nodeid] = marked
        # A subset must retain every item sharing a mutable parameter or fixture capture.
        for group in self._owners.values():
            if len(group) > 1:
                group_hash = hashlib.sha256(json.dumps(group).encode()).digest()
                for nodeid, index in group:
                    marks[nodeid] = hashlib.sha256(f"{marks[nodeid]}:{index}".encode() + group_hash).hexdigest()
        return {nodeid: mark for nodeid, mark in marks.items() if mark}

    def _test_function_binding(
        self, item: pytest.Function, containers: dict[int, tuple[int, Any]],
    ) -> tuple:
        files = self._source_files
        # As in pytest's own source reporting, unwrap a decorated test to find its
        # definition. Imported and inherited tests can live outside the collector.
        func = item.obj
        if isinstance(func, MethodType) and (func.__self__ is item.instance or func.__self__ is item.cls):
            func = func.__func__
        if not isinstance(func, FunctionType):
            raise ValueError("opaque pytest test callable")
        unwrapped = get_real_func(func)
        if not isinstance(unwrapped, FunctionType):
            raise ValueError("opaque pytest test definition")
        definition = unwrapped
        # Hypothesis publishes the user test separately from its generated runner.
        # Fingerprint the actual selected definition and its captures.
        if getattr(definition, "is_hypothesis_test", False):
            inner_test = getattr(getattr(definition, "hypothesis", None), "inner_test", None)
            if not isinstance(inner_test, FunctionType):
                raise ValueError("opaque Hypothesis test definition")
            definition = inner_test
        code = definition.__code__
        path = Path(code.co_filename)
        if not path.is_absolute():
            raise ValueError("missing pytest test definition file")
        # A file digest cannot distinguish two implementations selected under one
        # node ID. Record the definition even when the collector owns its file.
        location = (_path_identity(path, item.config.invocation_params.dir), code.co_firstlineno, code.co_qualname)
        inputs = _function_inputs(definition, files, containers)
        if path != item.path:
            self._target_files[str(path)] = files[path]
        # Wrapper state matters even when the original definition is in the
        # collection file. Bind every ordinary wrapper, including nested wrappers.
        # The supported Hypothesis runner is handled through its published user test.
        wrappers = []
        while func is not unwrapped:
            wrapped = getattr(func, "__wrapped__", None)
            if not isinstance(wrapped, FunctionType):
                raise ValueError("opaque pytest test wrapper")
            code = func.__code__
            wrapper_path = Path(code.co_filename)
            if not wrapper_path.is_absolute():
                raise ValueError("missing pytest test wrapper file")
            wrapper_inputs = _function_inputs(func, files, containers, wrapped=wrapped)
            if wrapper_path != item.path:
                self._target_files[str(wrapper_path)] = files[wrapper_path]
            wrappers.append((_path_identity(wrapper_path, item.config.invocation_params.dir),
                             code.co_firstlineno, code.co_qualname, wrapper_inputs))
            func = wrapped
        return (*location, inputs, wrappers) if wrappers else (*location, inputs)

    def _item_evidence(self, item: pytest.Item) -> str | None:
        disposition = _collection_outcome(item)
        callspec = getattr(item, "callspec", None)
        filters = [arg for mark in item.iter_markers("filterwarnings") for arg in mark.args]
        if disposition is None or any(type(arg) is not str for arg in filters):
            return None
        fixtures, definitions = _item_fixture_inputs(item)
        if self._record_fixture_plan is not None:
            self._record_fixture_plan(item, fixtures)
        inputs: dict[str, Any] = {"outcome": disposition, "warning_filters": filters}
        if callspec is not None:
            if not isinstance(item, pytest.Function):
                return None
            bindings = {}
            for name in callspec.params:
                defs = definitions.get(name)
                if not defs:
                    return None
                # Pytest implements direct values with a synthetic pass-through fixture.
                direct = defs[-1].func is get_direct_param_fixture_func
                bindings[name] = (direct, callspec._arg2scope[name].value, callspec.indices[name])
            inputs["bindings"] = bindings
        try:
            # One identity map covers every value the item can receive, including
            # aliases between fixture captures and parametrized inputs.
            containers: dict[int, tuple[int, Any]] = {}
            if isinstance(item, pytest.Function):
                inputs["test_function"] = self._test_function_binding(item, containers)
            elif callspec is None and not filters and not fixtures:
                return disposition
            if callspec is not None:
                inputs["parameters"] = _parameter_value(callspec.params, containers)
            # An overriding fixture can request its parent by the same name.
            root = item.config.invocation_params.dir
            inputs["fixtures"] = [
                (name, [_fixture_binding(definition, root, self._source_files, containers) for definition in definitions.get(name, ())])
                for name in fixtures
            ]
            encoded = json.dumps(inputs, separators=(",", ":")).encode()
        except (OSError, ValueError, RecursionError):
            return None
        # pytest's outer parameter mapping is bookkeeping, not a test input.
        for identity, (index, container) in containers.items():
            if type(container) in (list, dict) and (callspec is None or container is not callspec.params):
                self._owners.setdefault(identity, []).append((item.nodeid, index))
        # Only the digest crosses the worker and report boundaries.
        return hashlib.sha256(encoded).hexdigest()


def _mark_active(mark: pytest.Mark) -> bool | None:
    # Module-level boolean expressions have already run. Deferred expressions
    # and user-defined truth tests belong to pytest setup.
    conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
    if (conditions or "reason" in mark.kwargs) and not isinstance(mark.kwargs.get("reason"), str):
        return None
    for condition in conditions:
        if type(condition) not in (bool, int, float, type(None)):
            return None
        if condition:
            return True
    return not conditions


def _collection_outcome(item: pytest.Item) -> str | None:
    for mark in item.iter_markers("skipif"):
        active = _mark_active(mark)
        if active is None or active:
            return "skip" if active else None
    if item.get_closest_marker("skip") is not None:
        return "skip"
    disposition = ""
    if isinstance(item, TestCaseFunction):
        owners = (item.cls, item.obj)
        if any(getattr(owner, "__unittest_skip__", False) for owner in owners):
            disposition = "unittest_skip"
        elif any(getattr(owner, "__unittest_expecting_failure__", False) for owner in owners):
            disposition = "unittest_expected_failure"
    for mark in item.iter_markers("xfail"):
        active = _mark_active(mark)
        if active is None:
            return None
        if active:
            if getattr(item.config.option, "runxfail", False):
                return disposition
            run, strict = mark.kwargs.get("run", True), mark.kwargs.get("strict")
            raises = mark.kwargs.get("raises")
            if type(run) is not bool or type(strict) not in (bool, type(None)):
                return None
            matcher = None
            if raises is not None:
                exceptions = raises if isinstance(raises, tuple) else (raises,)
                if not all(isinstance(exc, type) and issubclass(exc, BaseException) for exc in exceptions):
                    return None
                matcher = [(exc.__module__, exc.__qualname__) for exc in exceptions]
            return json.dumps([disposition, "xfail", run, strict, matcher])
    return disposition


def _collection_plugins_digest(config: pytest.Config) -> str:
    manager = config.pluginmanager
    startup = config.stash[_startup_plugins]
    plugins, scoped = _plugin_inputs(manager, config.invocation_params.dir, exclude=startup)
    for name, plugin in startup.items():
        if plugin is not None and manager.get_plugin(name) is not plugin:
            if name == str(id(plugin)):
                name = f"{type(plugin).__module__}.{type(plugin).__qualname__}"
            elif Path(name).is_absolute():
                name = _path_identity(Path(name), config.invocation_params.dir)
            plugins.append(("unregistered", name))
    # In-tree, fixture-only conftests already have a selector-independent binding.
    # Include late scoped fixtures outside that tree just like startup fixtures.
    tree = config.stash[_release_conftests]
    plugins.extend(("conftest", path, digest) for path, digest in sorted(scoped.items()) if tree.get(path) != digest)
    return hashlib.sha256(json.dumps(plugins).encode()).hexdigest() if plugins else ""


def pytest_collectstart(collector: pytest.Collector) -> None:
    if isinstance(collector, pytest.File) and _MODE != "runtime":
        targets = collector.config.stash.setdefault(_target_files, {})
        path = collector.path
        if str(path) not in targets:
            targets[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> Iterator[None]:
    # Observe the selected items after the other collection hooks finish.
    yield
    config = session.config
    if _startup_plugins in config.stash:
        digest = _collection_plugins_digest(config)
        targets = config.stash.setdefault(_target_files, {})
        for path in {item.path for item in session.items}:
            if str(path) not in targets:
                targets[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        if hasattr(config, "workerinput"):
            config.stash[_collection_digest] = digest
            config.workeroutput["collection_plugins_digest"] = digest
        elif not config.pluginmanager.hasplugin("dsession"):
            config.stash[_collection_digest] = digest
            config.stash[_collected_ids] = [item.nodeid for item in session.items]


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    if _collection_digest not in config.stash:
        return
    digest = config.stash[_collection_digest]
    if _MODE == "execution":
        local_digest = (config.stash[_applied_settings].get("controller_plugins", "")
                        if config.pluginmanager.hasplugin("dsession") else digest)
        try:
            if _collection_plugins_digest(config) != local_digest:
                config.stash[_execution_blocker] = "registered pytest plugins changed during execution"
        except (ImportError, OSError, ValueError):
            config.stash[_execution_blocker] = "cannot fingerprint the final pytest plugins"
    blocker = config.stash.get(_execution_blocker, "")
    if hasattr(config, "workerinput"):
        config.workeroutput["execution_blocker"] = blocker
        return
    if _collected_ids in config.stash:
        settings = config.stash[_applied_settings].copy()
        settings.update({f"worker_{k}": v for k, v in config.stash.get(_worker_settings, {}).items()})
        runtime = config.stash.get(_execution_runtime, {})
        if runtime:
            runtime["workers"] = config.stash[_worker_inputs]
        writer = config.stash.get(xml_key, None)
        _write_observation(execution_blocker=blocker, outcome_marks=config.stash[_outcome_marks], junit_writer_prefix=(writer.prefix or "") if writer else None,
                           runtime=runtime, configuration_changes=settings, nodeids=config.stash[_collected_ids], collection_plugins_digest=digest,
                           target_files=config.stash[_target_files])


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, args: list[str]) -> Iterator[None]:
    # Keep the live list until parsing finishes, including changes made by
    # other wrappers as they unwind. Redirect pytest's parse-time debug writer.
    early_config.stash[_launcher_path] = tuple(Path(entry) for entry in sys.path if Path(entry) != Path(__file__).parent)
    early_config.stash[_effective_args] = args
    yield
    if _MODE != "execution" and early_config._parser.parse_known_args(args).debug:
        position = args.index("--") if "--" in args else len(args)
        args.insert(position, _debug_redirect)


def pytest_addhooks(pluginmanager: pytest.PytestPluginManager) -> None:
    # Observe the parsed settings before any cmdline hook or wrapper can mutate them.
    if _MODE != "execution":
        # Resolve the standard temp directory before a module queries it. Its
        # first lookup creates and unlinks a disposable permission-check file.
        tempfile.gettempdir()
        sys.addaudithook(_guard_import_outputs)
    _install_observer_dispatch(pluginmanager)
    pluginmanager.register(_ExecutionHooks() if _MODE == "execution" else _ProbeHooks())


class _ExecutionHooks:
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session: pytest.Session) -> None:
        if session.config.option.collectonly:
            session.config.stash[_execution_blocker] = "pytest collected tests without executing them"

    def pytest_sessionstart(self, session: pytest.Session) -> None:
        # Only the running item knows which optional fixtures test code requests.
        getfixturevalue = pytest.FixtureRequest.getfixturevalue

        def observe(request: pytest.FixtureRequest, argname: str) -> Any:
            if (request.session is session and argname != "request"
                    and argname not in request._pyfuncitem.stash.get(_fixture_plan, ())):
                session.config.stash[_execution_blocker] = "pytest requested a fixture outside the collected fixture plan"
            return getfixturevalue(request, argname)

        patch = pytest.MonkeyPatch()
        patch.setattr(pytest.FixtureRequest, "getfixturevalue", observe)
        session.config.add_cleanup(patch.undo)

    def pytest_cmdline_main(self, config: pytest.Config) -> None:
        try:
            runtime = _runtime_inputs(config)
        except (ValueError, OSError):
            # Unreadable launcher inputs prevent reuse but pytest still owns the run.
            runtime = {}
        if hasattr(config, "workerinput"):
            config.workeroutput["evidence_runtime"] = runtime
        else:
            config.stash[_execution_runtime] = runtime
            config.stash[_worker_inputs] = {}


class _ProbeHooks:
    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: WorkerController) -> None:
        # xdist starts another pytest parser in its gateway interpreter.
        # Register the observer before that parser processes configured plugins.
        node.gateway.remote_exec(
            f"from _pytest import config\nconfig.default_plugins += ({__name__!r},)"
        ).waitclose()

    @pytest.hookimpl(optionalhook=True, wrapper=True)
    def pytest_xdist_setupnodes(self, config: pytest.Config, specs: Sequence[XSpec]) -> Iterator[None]:
        yield
        if _worker_inputs in config.stash and any(not spec.popen or spec.chdir or spec.via for spec in specs):
            # xdist may rsync into another checkout when starting these transports.
            raise pytest.UsageError("runtime verification requires workers in the local checkout")

    def pytest_cmdline_main(self, config: pytest.Config) -> int | None:
        if _MODE in {"collection", "inputs"}:
            if _MODE == "collection" and not config.option.collectonly:
                raise pytest.UsageError("the evidence observer requires --collect-only")
            return None

        runtime = _runtime_inputs(config)
        distributed = getattr(config.option, "dist", "no") != "no" and config.option.tx
        if hasattr(config, "workerinput"):
            config.workeroutput["evidence_runtime"] = runtime
            _isolate_outputs(config)
            return wrap_session(config, _worker_lifecycle)
        if distributed:
            from xdist.workermanage import parse_tx_spec_config

            if config.option.px:
                raise pytest.UsageError("runtime verification cannot start proxy gateways")
            expected = len(parse_tx_spec_config(config))
            config.stash[_worker_inputs] = {}
            _isolate_outputs(config)
            status = wrap_session(config, _worker_lifecycle)
            workers = config.stash[_worker_inputs]
            if status or len(workers) != expected:
                raise pytest.UsageError("incomplete xdist worker environment observations")
            runtime["workers"] = workers
        _write_observation(**runtime)
        return 0

    @pytest.hookimpl(tryfirst=True)
    def pytest_configure(self, config: pytest.Config) -> None:
        # xdist normally disables its distributed session during --collect-only.
        # Bootstrap the requested workers, with a scheduler that sends no tests.
        distributed = getattr(config.option, "dist", "no") != "no" and config.option.tx
        if distributed or hasattr(config, "workerinput"):
            config.option.collectonly = False
            if _parsed_settings in config.stash:
                config.stash[_parsed_settings]["option.collectonly"] = "false"

    @pytest.hookimpl(optionalhook=True, tryfirst=True)
    def pytest_xdist_make_scheduler(self, config: pytest.Config) -> LoadScheduling:
        from xdist.scheduler import LoadScheduling

        if _MODE == "runtime":
            class RuntimeScheduler(LoadScheduling):
                @property
                def tests_finished(self) -> bool:
                    # Shut down each worker as it becomes ready, without assigning items.
                    return True

            return RuntimeScheduler(config)

        class CollectionScheduler(LoadScheduling):
            def schedule(self) -> None:
                # Worker collections were observed above. Assign no tests and let xdist shut down.
                pass

        return CollectionScheduler(config)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session: pytest.Session) -> bool | None:
        # Preserve execution-time collection semantics while verifying late plugins.
        # In distributed mode the scheduler handles shutdown without assigning tests.
        config = session.config
        if (_MODE == "inputs" and not hasattr(config, "workerinput")
                and not config.pluginmanager.hasplugin("dsession")):
            return True
        return None

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self) -> None:
        raise pytest.UsageError("the collection observer cannot run tests")
