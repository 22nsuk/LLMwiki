"""Find the ops/scripts modules that no entry point runs or imports."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .._compatibility_alias_policy import discover_flat_reexport_targets
from .makefile_commands_runtime import makefile_commands
from .script_lifecycle_policy import project_scripts
from .shell_command_runtime import PythonStart, python_starts

WORKFLOW_EXPRESSION_RE = re.compile(r"\$\{\{\s*(.*?)\s*\}\}", re.DOTALL)


def _module_name(vault: Path, path: Path) -> str:
    name = path.relative_to(vault).with_suffix("").as_posix().replace("/", ".")
    return name.removesuffix(".__init__")


def _imported_names(node: ast.AST, package: list[str]) -> Iterator[str]:
    if isinstance(node, ast.Import):
        yield from (alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        parents = package[: len(package) - node.level + 1] if node.level else []
        base = ".".join([*parents, *([node.module] if node.module else [])])
        yield base
        # "from package import module" names the module in the alias.
        yield from (f"{base}.{alias.name}" for alias in node.names)


def _names_in_tree(tree: ast.AST, package: list[str]) -> set[str]:
    return {name for node in ast.walk(tree) for name in _imported_names(node, package)}


def _referenced_names(path: Path, package: list[str]) -> set[str]:
    # The bytes, because a byte order mark or a first line may name the encoding.
    return _names_in_tree(ast.parse(path.read_bytes(), filename=str(path)), package)


class _Names:
    """Names that run or are imported, followed through the Python files outside ops/scripts.

    Such a file is no module that needs an entry point, but what it imports runs
    with it. Tests are not followed.
    """

    def __init__(self, vault: Path) -> None:
        self.vault = vault
        self.names: set[str] = set()
        self._read: set[Path] = set()

    def add_name(self, name: str, directory: Path) -> None:
        """Add a module that is imported, or run by "-m", from a file or shell in ``directory``."""
        self.names.add(name)
        parts = name.split(".")
        for length in range(1, len(parts) + 1):  # The packages above a module run first.
            *above, last = parts[:length]
            for root in (directory, self.vault):
                folder = root.joinpath(*above)
                found = next(
                    (path for path in (folder / last / "__init__.py", folder / f"{last}.py") if path.is_file()), None
                )
                if last and found:
                    self.add_file(found.resolve())
                    break

    def add_file(self, path: Path) -> None:
        if path in self._read or not path.is_relative_to(self.vault):
            return
        self._read.add(path)
        folder = path.parent.relative_to(self.vault).parts
        if folder[:2] == ("ops", "scripts"):
            self.names.add(_module_name(self.vault, path))
        elif folder[:1] != ("tests",):
            for name in _referenced_names(path, list(folder)):
                self.add_name(name, path.parent)

    def add_starts(self, starts: Iterable[PythonStart], directory: str = "") -> None:
        for start in starts:
            if file := start.file_run_in(self.vault, directory):
                self.add_file(file)
            try:
                names = _names_in_tree(ast.parse(start.code), [])
            except (SyntaxError, ValueError):
                names = set()  # Code that a shell variable completes cannot be read here.
            if start.module:
                names |= {start.module, f"{start.module}.__main__"}
            for name in names:
                self.add_name(name, self.vault / directory)


def _starts_in_shell(shell: str, command: str) -> list[PythonStart]:
    """Return the Python that a step starts in its shell. Only sh, bash and Python are read."""
    program = Path(shell.partition(" ")[0]).name
    if program.startswith("python"):
        return [PythonStart(code=command)]
    return list(python_starts(command)) if program in {"sh", "bash"} else []


def _files_that_github_runs(vault: Path) -> list[Path]:
    """Return the workflows and the composite actions. YAML beside or below them runs nothing."""
    github = vault / ".github"
    workflows = [path for suffix in ("yml", "yaml") for path in (github / "workflows").glob(f"*.{suffix}")]
    actions = [path for suffix in ("yml", "yaml") for path in (github / "actions").rglob(f"action.{suffix}")]
    return sorted([*workflows, *actions])


def _starts_in_steps(document: Any) -> Iterator[tuple[list[PythonStart], str]]:
    """Yield what each step of a workflow or a composite action starts, and in which directory.

    The rest of the file, such as the name of a step, runs nothing.
    """
    if not isinstance(document, dict):
        return
    for holder in (*(document.get("jobs") or {}).values(), document.get("runs") or {}):
        # Without a word on it, the runner decides: PowerShell on Windows, bash elsewhere.
        runner = str(holder.get("runs-on", "")).lower()
        settings = {"shell": "" if "windows" in runner or "${{" in runner else "bash"}
        for level in (document, holder):
            settings.update((level.get("defaults") or {}).get("run") or {})
        for step in holder.get("steps") or []:
            own = {**settings, **step}
            # An expression such as "${{ matrix.python }}" is one word to the shell.
            command = WORKFLOW_EXPRESSION_RE.sub(r"${{\1}}", str(own.get("run", "")))
            yield _starts_in_shell(str(own["shell"]), command), str(own.get("working-directory", ""))


def _entry_point_names(vault: Path) -> set[str]:
    entry_points = _Names(vault)
    for _target, command in makefile_commands(vault):
        entry_points.add_starts(python_starts(command))
    for target in project_scripts(vault).values():
        entry_points.add_name(target.split(":", maxsplit=1)[0].strip(), vault)
    for path in _files_that_github_runs(vault):
        with path.open("rb") as stream:
            for starts, directory in _starts_in_steps(yaml.safe_load(stream)):
                entry_points.add_starts(starts, directory)
    for path in sorted((vault / "tools").rglob("*.py")):
        entry_points.add_file(path)
    return entry_points.names


@dataclass(frozen=True)
class ScriptReferences:
    """The entry points and, for every module and package, the modules it uses."""

    entry_points: frozenset[str]
    uses: dict[str, frozenset[str]]
    packages: frozenset[str]

    def unreached(self, also_run: Iterable[str] = ()) -> set[str]:
        """Return the modules that neither an entry point nor ``also_run`` leads to."""
        reached: set[str] = set()
        pending = set(self.entry_points) | (set(also_run) & self.uses.keys())
        while pending:
            module = pending.pop()
            reached.add(module)
            pending |= self.uses[module] - reached
        return set(self.uses) - reached - self.packages


def scan_script_references(vault: Path) -> ScriptReferences:
    """Read who uses which module under ops/scripts.

    Entry points are Make recipes, console scripts, workflow and composite
    action steps, and the files under tools/. From there the scan follows import
    statements, wherever they stand in a file, and nothing else. It follows them
    through any Python file of the repository but a test. What a string
    says is not judged: it may be a command that is run or a hint that is
    printed. So a module that Python code starts by name needs a written reason,
    and so does one that only tests import.
    """
    resolved_vault = vault.resolve()
    paths = {
        _module_name(resolved_vault, path): path
        for path in sorted((resolved_vault / "ops" / "scripts").rglob("*.py"))
    }
    packages = frozenset(name for name, path in paths.items() if path.name == "__init__.py")
    # The table that the package itself imports by. A flat name outside it
    # cannot be imported, so it leads nowhere, whatever file has that name.
    flat_names = {
        target.alias_name: target.canonical_module
        for target in discover_flat_reexport_targets(resolved_vault / "ops" / "scripts").values()
    }

    def known(names: Iterable[str]) -> frozenset[str]:
        return frozenset({flat_names.get(name, name) for name in names} & paths.keys())

    uses: dict[str, frozenset[str]] = {}
    for module, path in paths.items():
        parent = module.rpartition(".")[0]
        package = module if module in packages else parent
        # Importing a module runs the packages above it first.
        used = _Names(resolved_vault)
        for name in {parent, *_referenced_names(path, package.split("."))}:
            used.add_name(name, resolved_vault)
        uses[module] = known(used.names)
    return ScriptReferences(known(_entry_point_names(resolved_vault)), uses, packages)
