"""Find the ops/scripts modules that no entry point runs or imports."""

from __future__ import annotations

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .makefile_runtime import (
    SCRIPT_MODULE_RE,
    makefile_script_module_targets,
    without_shell_comment,
)
from .script_lifecycle_policy import canonical_script_module, project_scripts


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


def _referenced_names(path: Path, package: list[str]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        names.update(_imported_names(node, package))
        names.update(_launched_names(node, package))
    return names


def _entry_point_names(vault: Path) -> set[str]:
    names = set(makefile_script_module_targets(vault))
    names.update(target.split(":", maxsplit=1)[0].strip() for target in project_scripts(vault).values())
    for path in sorted((vault / ".github" / "workflows").glob("*.y*ml")):
        for line in path.read_text(encoding="utf-8").splitlines():
            names.update(SCRIPT_MODULE_RE.findall(without_shell_comment(line)))
    for path in sorted((vault / "tools").glob("*.py")):
        names.update(_referenced_names(path, ["tools"]))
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

    Entry points are Make recipes, console scripts, workflow steps and the
    files under tools/. The scan follows imports, wherever they stand in a
    file, and modules started by name. A module that is only named in a
    string, such as a report's producer, is not used by that. Neither is one
    that only tests import.
    """
    resolved_vault = vault.resolve()
    paths = {
        _module_name(resolved_vault, path): path
        for path in sorted((resolved_vault / "ops" / "scripts").rglob("*.py"))
    }
    packages = frozenset(name for name, path in paths.items() if path.name == "__init__.py")

    def known(names: Iterable[str]) -> frozenset[str]:
        canonical = {
            name if name in paths else canonical_script_module(resolved_vault, name)
            for name in names
            if name.startswith("ops.scripts")
        }
        return frozenset(canonical & paths.keys())

    uses: dict[str, frozenset[str]] = {}
    for module, path in paths.items():
        parent = module.rpartition(".")[0]
        package = module if module in packages else parent
        # Importing a module runs the packages above it first.
        uses[module] = known({parent, *_referenced_names(path, package.split("."))})
    return ScriptReferences(known(_entry_point_names(resolved_vault)), uses, packages)
