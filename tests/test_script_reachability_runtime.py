from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ops.scripts.core.script_reachability_runtime import PythonImports, _matrix_jobs
from ops.scripts.core.shell_command_runtime import python_starts

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

# Several files are called "helpers". Which one an import finds depends on how Python was started.
IMPORTS = {
    "helpers.py": "",
    "support.py": "import ops.scripts.core.leaf",
    "ops/scripts/core/leaf.py": "",
    "ops/scripts/core/run.py": "import support, helpers",
    "checks/__init__.py": "from . import part",
    "checks/helpers.py": "",
    "checks/part.py": "from .. import helpers",  # Beyond the top: nothing.
    "checks/report.py": "import helpers",
    "checks/deep/inner.py": "from .. import helpers",
    "loose/first.py": "import helpers",
    "loose/helpers.py": "",
    "loose/second.py": "from . import helpers",
    "named/__init__.py": "from . import part",
    "named/part.py": "",
    "named/taken.py": "",
    "named/free.py": "",
    "named/user.py": "from named import taken, free, part",
    "named/direct.py": "import named.taken",
}


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    for name, statement in IMPORTS.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"with open({str(tmp_path / 'loaded')!r}, 'a') as log:\n    print({name!r}, file=log)\n"
            f"taken = 1\ntry:\n    {statement or 'pass'}\nexcept ImportError:\n    pass\n",
            encoding="utf-8",
        )
    return tmp_path.resolve()


@pytest.mark.parametrize(
    "command",
    [
        "python -m ops.scripts.core.run",
        "python -m checks.report",
        "python checks/report.py",
        "python -m checks.deep.inner",
        "python checks/deep/inner.py",
        "python loose/first.py",
        "python -m loose.first",
        "python -m loose.second",
        "python loose/second.py",
        "python -P -m loose.first",
        "python -m named.user",
        "python -m named.direct",
        "python -c 'import loose.first, checks.report'",
    ],
)
def test_an_import_finds_the_file_that_python_loads(vault: Path, command: str) -> None:
    subprocess.run(
        [sys.executable, "-B", *shlex.split(command)[1:]],
        cwd=vault,
        env={name: value for name, value in os.environ.items() if not name.startswith("PYTHON")},
        capture_output=True,
        check=False,
    )
    log = vault / "loaded"
    loaded = set(log.read_text(encoding="utf-8").split()) if log.exists() else set()
    imports = PythonImports(vault, {})
    found = imports.loaded_from(first for start in python_starts(command) for first in imports.of_start(start, vault))

    assert {path.relative_to(vault).as_posix() for path in found} == loaded


@pytest.mark.parametrize(
    ("matrix", "jobs"),
    [
        # The example in GitHub's documentation of "include".
        (
            "{fruit: [apple, pear], animal: [cat, dog], include: [{color: green}, {color: pink, animal: cat},"
            " {fruit: apple, shape: circle}, {fruit: banana}, {fruit: banana, animal: cat}]}",
            "[{fruit: apple, animal: cat, color: pink, shape: circle}, {fruit: apple, animal: dog, color: green,"
            " shape: circle}, {fruit: pear, animal: cat, color: pink}, {fruit: pear, animal: dog, color: green},"
            " {fruit: banana}, {fruit: banana, animal: cat}]",
        ),
        ("{os: [a, b], tier: [x, y], exclude: [{os: a, tier: x}, {os: b}]}", "[{os: a, tier: y}]"),
        # The excluded jobs are gone before an entry is included.
        ("{os: [a, b], exclude: [{os: a}], include: [{os: a}]}", "[{os: b}, {os: a}]"),
        ("{include: [{os: a}, {os: a, tier: x}]}", "[{os: a}, {os: a, tier: x}]"),
        ("{os: [a, b], exclude: [{os: '${{ inputs.x }}'}]}", "[]"),
        ("{os: '${{ fromJSON(inputs.x) }}'}", "[]"),
    ],
)
def test_a_matrix_gives_the_jobs_that_github_runs(matrix: str, jobs: str) -> None:
    assert _matrix_jobs(yaml.safe_load(matrix)) == yaml.safe_load(jobs)
