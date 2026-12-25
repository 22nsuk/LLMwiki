from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .shell_command_runtime import python_starts

INCLUDE_RE = re.compile(r"^(?P<optional>-)?include\s+(?P<paths>.+)$")
VARIABLE_ASSIGNMENT_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9_.-]+)\s*(?P<operator>\?=|:=|\+=|=)\s*(?P<value>.*)$"
)
VARIABLE_REFERENCE_RE = re.compile(
    r"\$\((?P<paren>[A-Za-z0-9_.-]+)\)|\$\{(?P<brace>[A-Za-z0-9_.-]+)\}"
)


@dataclass(frozen=True)
class MakeInclude:
    path: str
    optional: bool


def _variable_name(match: re.Match[str]) -> str:
    return str(match.group("paren") or match.group("brace") or "")


def _expand_make_variable_references(
    text: str,
    assignments: dict[str, list[str]],
) -> str:
    def replacement(match: re.Match[str]) -> str:
        variable = _variable_name(match)
        values = assignments.get(variable)
        if values is None:
            return match.group(0)
        return " ".join(values)

    return VARIABLE_REFERENCE_RE.sub(replacement, text)


def _record_makefile_assignment(
    assignments: dict[str, list[str]],
    line: str,
) -> None:
    if line.startswith("\t"):
        return
    assignment_match = VARIABLE_ASSIGNMENT_RE.match(line)
    if assignment_match is None:
        return
    variable = assignment_match.group("name")
    operator = assignment_match.group("operator")
    value = assignment_match.group("value")
    if operator == "+=":
        assignments.setdefault(variable, []).append(value)
    elif operator == "?=":
        assignments.setdefault(variable, [value])
    else:
        assignments[variable] = [value]


def _include_tokens(
    line: str,
    assignments: dict[str, list[str]] | None = None,
) -> list[MakeInclude]:
    if line.startswith("\t"):
        return []
    match = INCLUDE_RE.match(line.strip())
    if match is None:
        return []
    optional = bool(match.group("optional"))
    expanded_paths = _expand_make_variable_references(
        match.group("paths"),
        assignments or {},
    )
    tokens: list[MakeInclude] = []
    for token in expanded_paths.split():
        if not token or "$" in token:
            continue
        tokens.append(MakeInclude(path=token, optional=optional))
    return tokens


def makefile_source_paths(vault: Path, root: str = "Makefile") -> list[str]:
    resolved_vault = vault.resolve()
    seen: set[str] = set()
    ordered: list[str] = []
    assignments: dict[str, list[str]] = {}

    def visit(rel_path: str, *, optional: bool = False) -> None:
        normalized = Path(rel_path).as_posix()
        if normalized in seen:
            return
        path = resolved_vault / normalized
        if not path.is_file():
            if optional:
                return
            raise FileNotFoundError(f"missing required Make include: {normalized}")
        seen.add(normalized)
        ordered.append(normalized)
        for line in path.read_text(encoding="utf-8").splitlines():
            _record_makefile_assignment(assignments, line)
            for include_token in _include_tokens(line, assignments):
                matched_paths = sorted(resolved_vault.glob(include_token.path))
                if not matched_paths:
                    visit(include_token.path, optional=include_token.optional)
                    continue
                for include_path in matched_paths:
                    visit(
                        include_path.relative_to(resolved_vault).as_posix(),
                        optional=include_token.optional,
                    )

    visit(root)
    return ordered


def load_makefile_text(vault: Path, root: str = "Makefile") -> tuple[str, list[str]]:
    source_paths = makefile_source_paths(vault, root=root)
    resolved_vault = vault.resolve()
    chunks: list[str] = []
    for rel_path in source_paths:
        chunks.append(f"# source: {rel_path}")
        chunks.append((resolved_vault / rel_path).read_text(encoding="utf-8"))
    return "\n".join(chunks), source_paths


def _makefile_scan_paths(vault: Path) -> list[Path]:
    return [vault / "Makefile", *sorted((vault / "mk").glob("*.mk"))]


def _target_names(line: str) -> list[str]:
    target_text, separator, _tail = line.partition(":")
    if not separator:
        return []
    return [item.strip() for item in target_text.split() if item.strip()]


def _without_comment(value: str) -> str:
    """Drop the comment that ends the value of a Make variable."""
    return re.split(r"(?:^|(?<=[\s;]))#", value, maxsplit=1)[0]


def _with_variable_values(
    text: str,
    assignments: dict[str, list[str]],
    *,
    expanding: frozenset[str] = frozenset(),
) -> str:
    """Put the values of Make variables in their places, as Make hands them to the shell.

    PYTHON stays: its value asks Make which interpreter there is.
    """

    def value(match: re.Match[str]) -> str:
        name = _variable_name(match)
        if name == "PYTHON" or name in expanding or name not in assignments:
            return match.group(0)
        return " ".join(
            _with_variable_values(_without_comment(part), assignments, expanding=expanding | {name})
            for part in assignments[name]
        )

    return VARIABLE_REFERENCE_RE.sub(value, text)


def _read_makefile_lines(vault: Path) -> list[str]:
    lines: list[str] = []
    for path in _makefile_scan_paths(vault):
        if path.is_file():
            lines.extend(path.read_text(encoding="utf-8").splitlines())
    return lines


def _makefile_assignments(lines: list[str]) -> dict[str, list[str]]:
    assignments: dict[str, list[str]] = {}
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("\t"):
            continue
        assignment_match = VARIABLE_ASSIGNMENT_RE.match(line)
        if assignment_match is None:
            continue
        value = assignment_match.group("value")
        while value.rstrip().endswith("\\") and index < len(lines):
            value = value.rstrip()[:-1] + " " + lines[index].strip()
            index += 1
        _record_makefile_assignment(
            assignments,
            f"{assignment_match.group('name')} {assignment_match.group('operator')} {value}",
        )
    return assignments


def makefile_recipes(vault: Path) -> Iterator[tuple[list[str], str]]:
    """Yield the shell text of every recipe line with the targets it belongs to."""
    source = _read_makefile_lines(vault)
    assignments = _makefile_assignments(source)
    lines = iter(source)
    targets: list[str] = []
    for line in lines:
        while line.rstrip().endswith("\\") and (following := next(lines, None)) is not None:
            line = line.rstrip() + "\n" + following.removeprefix("\t")
        recipe = ""
        if line.startswith("\t"):
            recipe = line
        elif (
            not line.strip()
            or line.lstrip().startswith(("#", ".PHONY:"))
            or VARIABLE_ASSIGNMENT_RE.match(line) is not None
        ):
            targets = []
        else:
            rule, _separator, recipe = line.partition(";")
            targets = _target_names(rule)
            if "#" in rule:  # The rest of the line is a comment.
                recipe = ""
        if targets and recipe.strip():
            # "@", "-" and "+" in front of a recipe line speak to Make.
            yield targets, _with_variable_values(recipe.lstrip("\t @+-"), assignments)


def makefile_script_module_targets(vault: Path) -> dict[str, list[str]]:
    modules: dict[str, set[str]] = {}
    for targets, command in makefile_recipes(vault):
        for start in python_starts(command):
            if start.module.startswith("ops.scripts."):
                modules.setdefault(start.module, set()).update(targets)
    return {module: sorted(targets) for module, targets in sorted(modules.items())}
