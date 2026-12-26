"""Find the ops/scripts modules that no entry point runs or imports."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from itertools import product
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from .._compatibility_alias_policy import discover_flat_reexport_targets
from .makefile_commands_runtime import makefile_commands
from .script_lifecycle_policy import project_scripts
from .shell_command_runtime import PythonStart, python_starts

MATRIX_VALUE_RE = re.compile(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}")
WORKFLOW_EXPRESSION_RE = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.DOTALL)


def _imported_names(node: ast.AST, package: list[str]) -> Iterator[tuple[str, str]]:
    """Yield each module that is imported and what is asked of it, which may be a module as well."""
    if isinstance(node, ast.Import):
        yield from ((alias.name, "") for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.level <= len(package):  # Python stops at more dots.
        parents = package[: len(package) - node.level + 1] if node.level else []
        base = ".".join([*parents, *([node.module] if node.module else [])])
        yield from ((base, alias.name) for alias in node.names)


def _names_in_tree(tree: ast.AST, package: str = "") -> set[tuple[str, str]]:
    parents = package.split(".") if package else []
    return {name for node in ast.walk(tree) for name in _imported_names(node, parents)}


def _has_attribute(tree: ast.Module, package: list[str], name: str) -> bool:
    """Tell whether a package itself defines the name. Behind a condition is not certain."""
    for statement in tree.body:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names = [statement.name]
        elif isinstance(statement, ast.Import | ast.ImportFrom):
            # "from . import name" in the package loads the module.
            loaded = {asked for base, asked in _imported_names(statement, package) if base == ".".join(package)}
            names = [
                alias.asname or alias.name.partition(".")[0] for alias in statement.names if alias.name not in loaded
            ]
        elif isinstance(statement, ast.Assign) or (isinstance(statement, ast.AnnAssign) and statement.value):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            names = [
                node.id
                for target in targets
                for node in ast.walk(target)
                if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
            ]
        else:
            continue
        if name in names:
            return True
    return False


class _Loaded(NamedTuple):
    """A file as one process loads it, which decides what its imports find."""

    path: Path
    package: str
    # The folder that the process searches first: its own, or that of the script it is given.
    first: Path | None


class PythonImports:
    """Find the files of the repository that Python loads. Tests are not followed."""

    def __init__(self, vault: Path, flat_names: dict[str, str]) -> None:
        self._vault = vault
        # The table that ops.scripts itself imports by. A flat name outside it
        # cannot be imported, so it leads nowhere, whatever file has that name.
        self._flat_names = flat_names
        self._trees: dict[Path, ast.Module] = {}
        self._names: dict[tuple[Path, str], set[tuple[str, str]]] = {}

    def _tree(self, path: Path) -> ast.Module:
        if path not in self._trees:
            # The bytes, because a byte order mark or a first line may name the encoding.
            self._trees[path] = ast.parse(path.read_bytes(), filename=str(path))
        return self._trees[path]

    @staticmethod
    def _is_module(folder: Path, name: str) -> bool:
        return (folder / name / "__init__.py").is_file() or (folder / f"{name}.py").is_file()

    def of_name(self, name: str, first: Path | None, member: str = "") -> Iterator[_Loaded]:
        """Yield the files that an import of ``name`` loads: its packages and the module.

        "from name import member" loads a module of that name unless ``name`` has an attribute of it.
        """
        name = self._flat_names.get(name, name)
        if member:
            name = self._flat_names.get(f"{name}.{member}", f"{name}.{member}")
        parts = name.split(".")
        # Behind that folder comes what is installed. Of this repository that is only "ops".
        folders = [folder for folder in (first, self._vault if parts[0] == "ops" else None) if folder]
        # A folder without __init__.py is a package as well, but only when nothing else has the name.
        ways = [folder for folder in folders if self._is_module(folder, parts[0])]
        ways += [folder for folder in folders if (folder / parts[0]).is_dir()]
        if not ways:
            return
        folder = ways[0]
        for index, part in enumerate(parts):
            if not part:
                return
            package = folder / "__init__.py"
            is_member = bool(member and index) and index == len(parts) - 1 and package.is_file()
            if is_member and _has_attribute(self._tree(package), parts[:index], member):
                return
            if (folder / part / "__init__.py").is_file():
                yield _Loaded(folder / part / "__init__.py", ".".join(parts[: index + 1]), first)
            elif (folder / f"{part}.py").is_file():
                yield _Loaded(folder / f"{part}.py", ".".join(parts[:index]), first)
                return
            folder /= part

    def of_start(self, start: PythonStart, directory: Path) -> Iterator[_Loaded]:
        """Yield the files that a start of Python in ``directory`` loads first."""
        if file := start.file_run_in(self._vault, directory):
            yield _Loaded(file, "", file.parent if start.searches_its_folder else None)
        try:
            names = _names_in_tree(ast.parse(start.code))
        except (SyntaxError, ValueError):
            names = set()  # Code that a shell variable completes cannot be read here.
        if start.module:
            names |= {(start.module, ""), (f"{start.module}.__main__", "")}
        for name, member in names:
            yield from self.of_name(name, directory if start.searches_its_folder else None, member)

    def loaded_from(self, starts: Iterable[_Loaded]) -> set[Path]:
        """Return these files and all that they import, directly or not."""
        seen: set[_Loaded] = set()
        pending = list(starts)
        while pending:
            loaded = pending.pop()
            path = loaded.path.resolve()
            if loaded in seen or not path.is_relative_to(self._vault):
                continue
            seen.add(loaded)
            if path.relative_to(self._vault).parts[0] == "tests":
                continue
            known = (path, loaded.package)
            if known not in self._names:
                self._names[known] = _names_in_tree(self._tree(path), loaded.package)
            for name, member in self._names[known]:
                pending.extend(self.of_name(name, loaded.first, member))
        return {loaded.path.resolve() for loaded in seen}


def _starts_in_shell(shell: str, command: str) -> list[PythonStart]:
    """Return the Python that a step starts in its shell. Only sh, bash and Python are read."""
    program = Path(shell.partition(" ")[0]).name
    if program.startswith("python"):
        return [PythonStart(code=command, searches_its_folder=False)]  # A script in a folder of the runner.
    return list(python_starts(command)) if program in {"sh", "bash"} else []


def _files_that_github_runs(vault: Path) -> list[Path]:
    """Return the workflows and the composite actions. YAML beside or below them runs nothing."""
    github = vault / ".github"
    workflows = [path for suffix in ("yml", "yaml") for path in (github / "workflows").glob(f"*.{suffix}")]
    actions = [path for suffix in ("yml", "yaml") for path in (github / "actions").rglob(f"action.{suffix}")]
    return sorted([*workflows, *actions])


def _matrix_jobs(matrix: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the jobs of a matrix. None of them, when an expression computes a part of it.

    As GitHub documents it, the excluded jobs are taken away first. An included entry then adds
    its values to every job of the axes, over those of an earlier entry but not over those of
    the axes. Where it fits no job, it is one itself.
    """
    if "${{" in str(matrix) or not all(isinstance(part, list) for part in matrix.values()):
        return []
    axes = {name: values for name, values in matrix.items() if name not in {"include", "exclude"}}
    of_axes = [dict(zip(axes, values, strict=True)) for values in product(*axes.values())] if axes else []
    left_out = matrix.get("exclude", [])
    jobs = [(job, dict(job)) for job in of_axes if not any(entry.items() <= job.items() for entry in left_out)]
    apart = []
    for entry in matrix.get("include", []):
        fitting = [job for own, job in jobs if {**own, **entry} == {**entry, **own}]
        for job in fitting:
            job.update(entry)
        if not fitting:
            apart.append(entry)
    return [job for _own, job in jobs] + apart


def _with_values(text: str, job: dict[str, Any]) -> str:
    return MATRIX_VALUE_RE.sub(lambda name: str(job.get(name[1], name[0])), text)


def _runs_beside_windows(holder: dict[str, Any]) -> bool:
    """Tell whether a job, or one of its matrix, has a runner that is known not to be Windows."""
    runner = str(holder.get("runs-on", ""))
    matrix = (holder.get("strategy") or {}).get("matrix")
    runners = [runner]
    if isinstance(matrix, dict) and "${{" in runner:
        runners = [_with_values(runner, job) for job in _matrix_jobs(matrix)]
    return any("windows" not in name.lower() and "${{" not in name for name in runners)


def _starts_in_steps(document: Any) -> Iterator[tuple[list[PythonStart], str]]:
    """Yield what each step of a workflow or a composite action starts, and in which directory.

    The rest of the file, such as the name of a step, runs nothing.
    """
    if not isinstance(document, dict):
        return
    for holder in (*(document.get("jobs") or {}).values(), document.get("runs") or {}):
        # Without a word on it, the runner decides: PowerShell on Windows, bash elsewhere.
        settings = {"shell": "bash" if _runs_beside_windows(holder) else ""}
        for level in (document, holder):
            settings.update((level.get("defaults") or {}).get("run") or {})
        for step in holder.get("steps") or []:
            own = {**settings, **step}
            # An expression such as "${{ matrix.python }}" is one word to the shell.
            command = WORKFLOW_EXPRESSION_RE.sub(r"${{\1}}", str(own.get("run", "")))
            yield _starts_in_shell(str(own["shell"]), command), str(own.get("working-directory", ""))


def _entry_points(vault: Path, imports: PythonImports) -> Iterator[_Loaded]:
    for _target, command in makefile_commands(vault):
        for start in python_starts(command):
            yield from imports.of_start(start, vault)
    for target in project_scripts(vault).values():
        yield from imports.of_name(target.split(":", maxsplit=1)[0].strip(), first=None)
    for path in _files_that_github_runs(vault):
        with path.open("rb") as stream:
            for starts, directory in _starts_in_steps(yaml.safe_load(stream)):
                for start in starts:
                    yield from imports.of_start(start, (vault / directory).resolve())
    for path in sorted((vault / "tools").rglob("*.py")):
        # Run as a file or by name.
        yield _Loaded(path, "", path.parent)
        yield _Loaded(path, ".".join(path.parent.relative_to(vault).parts), vault)


class ScriptReferences:
    """The modules under ops/scripts, and which of them the entry points lead to."""

    def __init__(self, vault: Path) -> None:
        self._vault = vault.resolve()
        scripts = self._vault / "ops" / "scripts"
        self.modules = {
            ".".join(path.relative_to(self._vault).with_suffix("").parts): path.resolve()
            for path in sorted(scripts.rglob("*.py"))
            if path.name != "__init__.py"
        }
        self._imports = PythonImports(
            self._vault,
            {
                target.alias_name: target.canonical_module
                for target in discover_flat_reexport_targets(scripts).values()
            },
        )
        self._entry_points = list(_entry_points(self._vault, self._imports))

    def unreached(self, also_run: Iterable[str] = ()) -> set[str]:
        """Return the modules that neither an entry point nor ``also_run`` leads to."""
        also_loaded = [
            loaded
            for name in set(also_run) & self.modules.keys()
            for loaded in self._imports.of_name(name, self._vault)
        ]
        reached = self._imports.loaded_from([*self._entry_points, *also_loaded])
        return {name for name, path in self.modules.items() if path not in reached}


def scan_script_references(vault: Path) -> ScriptReferences:
    """Read who uses which module under ops/scripts.

    Entry points are Make recipes, console scripts, workflow and composite
    action steps, and the files under tools/. From there the scan follows import
    statements, wherever they stand in a file, and nothing else. It follows them
    through any Python file of the repository but a test, and each finds the file
    that it finds for the process it runs in. What a string says is not judged:
    it may be a command that is run or a hint that is printed. So a module that
    Python code starts by name needs a written reason, and so does one that only
    tests import.
    """
    return ScriptReferences(vault)
