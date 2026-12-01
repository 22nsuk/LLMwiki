"""Private pytest plugin run inside the selected launcher by the evidence reporter."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shlex
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest


def _write_observation(**fields: object) -> None:
    Path(__file__).with_suffix(".json").write_text(json.dumps(fields), encoding="utf-8")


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
    addopts = early_config.getini("addopts")
    env_addopts = os.getenv("PYTEST_ADDOPTS", "")
    config_file = early_config.inipath
    # A selector path can cause pytest to discover a different config file.
    config_digest = hashlib.sha256(config_file.read_bytes()).hexdigest() if config_file else None
    settings = [sys.warnoptions, env_addopts, os.getenv("PYTEST_PLUGINS", ""), addopts,
                config_digest, options.plugins]
    _write_observation(
        python_version=platform.python_version(), pytest_version=pytest.__version__,
        optimize=sys.flags.optimize, autoload_disabled=disabled, disable_autoload_option=option,
        options_digest=hashlib.sha256(json.dumps(settings).encode()).hexdigest(),
        configured_args=[*addopts, *shlex.split(env_addopts)],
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
