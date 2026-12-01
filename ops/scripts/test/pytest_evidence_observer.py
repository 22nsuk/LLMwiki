"""Private pytest plugin run inside the selected launcher by the evidence reporter."""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata as metadata
import json
import os
import platform
import shutil
import sys
from collections.abc import Iterator, Mapping
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from xdist.scheduler import LoadScheduling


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


def _plugin_code_digest(plugin: object) -> str:
    if isinstance(plugin, ModuleType):
        module = plugin
    else:
        module = sys.modules[getattr(plugin, "__module__", type(plugin).__module__)]

    archive = getattr(module.__loader__, "archive", None)
    if archive:
        # zipimport paths are archive members, not individually readable files.
        with Path(archive).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    # Editable distributions may omit the source from RECORD. Include helpers
    # that fixtures import during execution. Stop at shared namespace packages.
    package = module
    while "." in package.__name__:
        parent = sys.modules[package.__name__.rpartition(".")[0]]
        if not getattr(parent, "__file__", None):
            break
        package = parent
    hashes = {}
    code_suffixes = (".py", ".pyc", *EXTENSION_SUFFIXES)
    for index, root in enumerate(map(Path, getattr(package, "__path__", ()))):
        for path in root.rglob("*"):
            relative = path.relative_to(root)
            if "__pycache__" in relative.parts or not path.name.endswith(code_suffixes):
                continue
            if path.is_file():
                hashes[f"{index}/{relative.as_posix()}"] = hashlib.sha256(path.read_bytes()).hexdigest()
    if module.__file__:
        hashes["<entry>"] = hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()


def _plugin_inputs(
    manager: pytest.PytestPluginManager, invocation_dir: Path,
) -> tuple[list[tuple], dict[str, str]]:
    # Pluggy records distribution metadata only for entry-point loading. The
    # same installed plugin may instead be imported by module name with -p.
    entry_points = dict(manager.list_plugin_distinfo())
    owners: Mapping[str, list[str]] | None = None
    inputs: list[tuple] = []
    scoped_conftests: dict[str, str] = {}
    for name, plugin in manager.list_name_plugin():
        if isinstance(plugin, ModuleType) and plugin in manager._conftest_plugins:
            path = Path(name)
            identity = _path_identity(path, invocation_dir)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if manager.get_hookcallers(plugin):
                # Hooks can act globally or only when registered before startup.
                inputs.append(("conftest", identity, digest))
            else:
                scoped_conftests[identity] = digest
        elif plugin in entry_points:
            dist = entry_points[plugin]
            inputs.append((name, getattr(plugin, "__name__", None), dist.project_name, dist.version,
                           _plugin_code_digest(plugin)))
        elif isinstance(plugin, ModuleType):
            module = plugin.__name__
            if module == __name__ or module.partition(".")[0] == "_pytest":
                continue
            if owners is None:
                owners = metadata.packages_distributions()
            packages = sorted(owners.get(module.partition(".")[0], []))
            versions = [(package, metadata.version(package)) for package in packages]
            inputs.append((name, module, versions, _plugin_code_digest(plugin)))
    return inputs, scoped_conftests


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, args: list[str]) -> Iterator[None]:
    options = early_config.known_args_namespace
    if os.environ["LLMWIKI_PYTEST_OBSERVATION"] == "collection":
        # pytest opens its debug log immediately after command-line parsing.
        if getattr(options, "debug", None):
            position = args.index("--") if "--" in args else len(args)
            args.insert(position, f"--debug={os.devnull}")
        yield
        return
    option = getattr(options, "disable_plugin_autoload", False)
    disabled = bool(os.getenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD") or option)
    # pytest prepends ini and environment addopts before parsing the invocation.
    # Reading getini("addopts") again can return a later override instead.
    invocation = early_config.invocation_params.args
    prefix_length = len(args) - len(invocation)
    configured_args = args[:prefix_length] if tuple(args[prefix_length:]) == invocation else args
    # Let pytest import initial conftests and their transitive pytest_plugins.
    # Stop before pytest configures output writers, collects items or runs tests.
    yield
    config_file = early_config.inipath
    # A selector path can cause pytest to discover a different config file.
    config_digest = hashlib.sha256(config_file.read_bytes()).hexdigest() if config_file else None
    invocation_dir = early_config.invocation_params.dir
    plugins, scoped_conftests = _plugin_inputs(early_config.pluginmanager, invocation_dir)
    settings = [sys.warnoptions, configured_args, os.getenv("PYTEST_ADDOPTS", ""), os.getenv("PYTEST_PLUGINS", ""),
                config_digest, _path_identity(config_file, invocation_dir) if config_file else None,
                _path_identity(early_config.rootpath, invocation_dir), options.plugins,
                plugins, _argument_file_inputs(args)]
    _write_observation(
        python_version=platform.python_version(), pytest_version=pytest.__version__,
        optimize=sys.flags.optimize, autoload_disabled=disabled, disable_autoload_option=option,
        options_digest=hashlib.sha256(json.dumps(settings).encode()).hexdigest(),
        cache_dependent_selection=any(getattr(options, key, False)
                                      for key in ("lf", "stepwise", "stepwise_skip", "stepwise_reset")),
        scoped_conftests=scoped_conftests, configured_args=configured_args, junit_prefix=getattr(options, "junitprefix", None) or "",
    )
    raise SystemExit(0)


def _snapshot_cache(cache: Path, snapshot: Path) -> None:
    def copy_file(source: str, destination: str) -> str:
        path = Path(source)
        if path.is_symlink() and not path.exists():
            # Preserve dangling links without letting writes through a snapshot
            # link create files in the original cache or an external directory.
            target = path.resolve()
            if target.is_relative_to(cache):
                private_target = snapshot / target.relative_to(cache)
            else:
                missing = snapshot.parent / "missing-targets"
                missing.mkdir(exist_ok=True)
                private_target = missing / hashlib.sha256(os.fsencode(target)).hexdigest()
            Path(destination).symlink_to(private_target)
            return destination
        return shutil.copy2(source, destination)

    # Cache.get/set and Cache.mkdir own these two directories.
    for prefix in ("v", "d"):
        if (cache / prefix).is_dir():
            shutil.copytree(cache / prefix, snapshot / prefix, copy_function=copy_file)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    # Configuration and plugin discovery are complete. Suppress the output
    # writers before pytest_configure opens them, including paths from addopts.
    if not config.option.collectonly:
        raise pytest.UsageError("the evidence observer requires --collect-only")
    config.option.xmlpath = None
    config.option.log_file = os.devnull
    private = Path(__file__).parent / str(os.getpid())
    private.mkdir(exist_ok=True)
    config.option.basetemp = str(private / "basetemp")
    if config.pluginmanager.hasplugin("cacheprovider"):
        cache = pytest.Cache.cache_dir_from_config(config, _ispytest=True)
        snapshot = private / "cache"
        if not config.option.cacheclear:
            _snapshot_cache(cache.resolve(), snapshot)
        config._inicache["cache_dir"] = str(snapshot)


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # xdist normally disables its distributed session during --collect-only.
    # Bootstrap the requested workers, with a scheduler that sends no tests.
    distributed = getattr(config.option, "dist", "no") != "no" and config.option.tx
    if distributed or hasattr(config, "workerinput"):
        config.option.collectonly = False


@pytest.hookimpl(optionalhook=True, tryfirst=True)
def pytest_xdist_make_scheduler(config: pytest.Config) -> LoadScheduling:
    from xdist.scheduler import LoadScheduling

    class CollectionScheduler(LoadScheduling):
        def schedule(self) -> None:
            collections = iter(self.node2collection.values())
            nodeids = next(collections)
            if any(other != nodeids for other in collections):
                raise pytest.UsageError("pytest workers collected different node IDs")
            _write_observation(nodeids=sorted(nodeids))
            # No pending items: xdist will shut down the workers normally.

    return CollectionScheduler(config)


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol() -> None:
    raise pytest.UsageError("the collection observer cannot run tests")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> Iterator[None]:
    # Observe the selected items after the other collection hooks finish.
    yield
    if not hasattr(session.config, "workerinput"):
        _write_observation(nodeids=sorted(item.nodeid for item in session.items))
