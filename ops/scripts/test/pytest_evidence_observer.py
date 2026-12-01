"""Private pytest plugin run inside the selected launcher by the evidence reporter."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest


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


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, args: list[str]) -> None:
    options = early_config.known_args_namespace
    if os.environ["LLMWIKI_PYTEST_OBSERVATION"] == "collection":
        # pytest opens its debug log immediately after command-line parsing.
        if getattr(options, "debug", None):
            position = args.index("--") if "--" in args else len(args)
            args.insert(position, f"--debug={os.devnull}")
        return
    option = getattr(options, "disable_plugin_autoload", False)
    disabled = bool(os.getenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD") or option)
    # pytest prepends ini and environment addopts before parsing the invocation.
    # Reading getini("addopts") again can return a later override instead.
    invocation = early_config.invocation_params.args
    prefix_length = len(args) - len(invocation)
    configured_args = args[:prefix_length] if tuple(args[prefix_length:]) == invocation else args
    config_file = early_config.inipath
    # A selector path can cause pytest to discover a different config file.
    config_digest = hashlib.sha256(config_file.read_bytes()).hexdigest() if config_file else None
    invocation_dir = early_config.invocation_params.dir
    manager = early_config.pluginmanager
    distributions = [
        (manager.get_name(plugin), getattr(plugin, "__name__", None), dist.project_name, dist.version)
        for plugin, dist in manager.list_plugin_distinfo()
        if manager.is_registered(plugin)
    ]
    settings = [sys.warnoptions, configured_args, os.getenv("PYTEST_ADDOPTS", ""), os.getenv("PYTEST_PLUGINS", ""),
                config_digest, _path_identity(config_file, invocation_dir) if config_file else None,
                _path_identity(early_config.rootpath, invocation_dir), options.plugins,
                distributions, _argument_file_inputs(args)]
    _write_observation(
        python_version=platform.python_version(), pytest_version=pytest.__version__,
        optimize=sys.flags.optimize, autoload_disabled=disabled, disable_autoload_option=option,
        options_digest=hashlib.sha256(json.dumps(settings).encode()).hexdigest(),
        cache_dependent_selection=any(getattr(options, key, False)
                                      for key in ("lf", "stepwise", "stepwise_skip", "stepwise_reset")),
        configured_args=configured_args,
    )
    raise SystemExit(0)


@pytest.hookimpl(tryfirst=True)
def pytest_cmdline_main(config: pytest.Config) -> None:
    # Configuration and plugin discovery are complete. Suppress the output
    # writers before pytest_configure opens them, including paths from addopts.
    if not config.option.collectonly:
        raise pytest.UsageError("the evidence observer requires --collect-only")
    config.option.xmlpath = None
    config.option.log_file = os.devnull
    if config.option.basetemp:
        config.option.basetemp = str(Path(__file__).parent / "basetemp")
    if getattr(config.option, "cacheclear", False):
        # Cache.for_config consults getini before clearing the directory. An
        # empty private cache gives collection the same initial state safely.
        config._inicache["cache_dir"] = str(Path(__file__).parent / "cache")


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> Iterator[None]:
    # Observe the selected items after the other collection hooks finish.
    yield
    _write_observation(nodeids=sorted(item.nodeid for item in session.items))
