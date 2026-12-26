from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ops.scripts.core.makefile_runtime import makefile_source_paths

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKE = shutil.which("make")

pytestmark = [pytest.mark.public, pytest.mark.report_contract]


def _files_that_make_reads(vault: Path) -> list[str]:
    if MAKE is None:
        pytest.skip("make is not installed")
    printed = subprocess.run(
        [MAKE, "-pRrq", "no-such-target"],
        cwd=vault,
        env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    ).stdout
    return next(line for line in printed.split("\n") if line.startswith("MAKEFILE_LIST := ")).split()[2:]


def test_the_files_of_this_repository_are_those_that_make_reads() -> None:
    assert makefile_source_paths(REPO_ROOT) == _files_that_make_reads(REPO_ROOT)


def test_a_comment_ends_where_it_ends_for_make(tmp_path: Path) -> None:
    # Python's splitlines() ends a line at each of these characters. Make does not.
    comments = "".join(f"# note{end}include missing.mk\n" for end in "\x0b\x0c\x1c\x85\u2028\u2029")
    (tmp_path / "Makefile").write_text(f"{comments}include more.mk\nreport:\n", encoding="utf-8")
    (tmp_path / "more.mk").touch()

    assert makefile_source_paths(tmp_path) == _files_that_make_reads(tmp_path) == ["Makefile", "more.mk"]
