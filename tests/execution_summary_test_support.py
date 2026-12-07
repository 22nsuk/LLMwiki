from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from ops.scripts.core.command_runtime import TimedProcessResult
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.test.test_execution_command_runtime import (
    CollectedInputs,
    probe_collected_inputs,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:
        if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
            pytest.skip("symlink creation requires Windows privileges")
        raise


def _result(
    *,
    returncode: int,
    stdout: str = "",
    stderr: str = "",
    timed_out: bool = False,
    termination_reason: str = "completed",
) -> TimedProcessResult:
    return TimedProcessResult(
        args=["python", "-m", "pytest"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        timeout_seconds=30,
        termination_reason=termination_reason,
    )


def _passing_execution(command: list[str], *, cwd: Path, stdout: str, **kwargs: Any) -> tuple[TimedProcessResult, CollectedInputs]:
    # A successful pytest execution always supplies its collection observation.
    inputs = probe_collected_inputs(cwd, command, kwargs.get("timeout_seconds", 30))
    assert inputs is not None
    return _result(returncode=0, stdout=stdout), inputs


def _fixed_context() -> RuntimeContext:
    return RuntimeContext(
        display_timezone=dt.UTC,
        clock=lambda: dt.datetime(2026, 4, 29, 0, 0, tzinfo=dt.UTC),
    )


@pytest.fixture(autouse=True)
def python_for_test_commands(monkeypatch):
    # Fixtures launching "python" need the interpreter with the test dependencies.
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
