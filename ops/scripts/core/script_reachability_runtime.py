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
from .makefile_runtime import makefile_recipes
from .script_lifecycle_policy import project_scripts
from .shell_command_runtime import PythonStart, python_starts
from .workflow_action_pins import workflow_files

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


def _launched_names(node: ast.AST, package: list[str]) -> Iterator[str]:
    """Modules started by name: ``[..., "-m", "ops.scripts.x"]`` or a sibling file."""
    if isinstance(node, (ast.List, ast.Tuple)):
        for flag, module in zip(node.elts, node.elts[1:], strict=False):
            if (
                isinstance(flag, ast.Constant)
                and flag.value == "-m"
                and isinstance(module, ast.Constant)
                and isinstance(module.value, str)
            ):
                yield module.value
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_name"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and str(node.args[0].value).endswith(".py")
    ):
        yield ".".join([*package, str(node.args[0].value).removesuffix(".py")])


def _names_in_tree(tree: ast.AST, package: list[str]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        names.update(_imported_names(node, package))
        names.update(_launched_names(node, package))
    return names


def _referenced_names(path: Path, package: list[str]) -> set[str]:
    return _names_in_tree(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)), package)


def _started_names(starts: Iterable[PythonStart]) -> set[str]:
    names: set[str] = set()
    for start in starts:
        names.add(start.module)
        try:
            names.update(_names_in_tree(ast.parse(start.code), []))
        except (SyntaxError, ValueError):
            continue  # Code that a shell variable completes cannot be read here.
    return names


def _step_starts(document: Any) -> Iterator[PythonStart]:
    """Yield the Python that the steps of a workflow or a composite action start.

    The rest of the file, such as the name of a step, runs nothing.
    """
    if not isinstance(document, dict):
        return
    for holder in (*(document.get("jobs") or {}).values(), document.get("runs") or {}):
        for step in holder.get("steps") or []:
            # An expression such as "${{ matrix.python }}" is one word to the shell.
            command = WORKFLOW_EXPRESSION_RE.sub(r"${{\1}}", str(step.get("run", "")))
            if str(step.get("shell", "")).startswith("python"):
                yield PythonStart(code=command)
            else:
                yield from python_starts(command)


def _entry_point_names(vault: Path) -> set[str]:
    names: set[str] = set()
    for _targets, command in makefile_recipes(vault):
        names.update(_started_names(python_starts(command)))
    names.update(target.split(":", maxsplit=1)[0].strip() for target in project_scripts(vault).values())
    for path in workflow_files(vault):
        with path.open(encoding="utf-8") as stream:
            names.update(_started_names(_step_starts(yaml.safe_load(stream))))
    for path in sorted((vault / "tools").rglob("*.py")):
        names.update(_referenced_names(path, list(path.parent.relative_to(vault).parts)))
    return names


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
    action steps, and the files under tools/. The scan follows imports,
    wherever they stand in a file, and modules started by name. A module that
    is only named in a string, such as a report's producer, a step's name or
    a printed hint, is not used by that. Neither is one that only tests import.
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
        uses[module] = known({parent, *_referenced_names(path, package.split("."))})
    return ScriptReferences(known(_entry_point_names(resolved_vault)), uses, packages)
