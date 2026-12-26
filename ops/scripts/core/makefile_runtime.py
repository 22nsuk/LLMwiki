from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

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
        # Make passes over a byte order mark. Only a line feed ends a line for it, but
        # splitlines() ends one at more characters.
        for line in path.read_text(encoding="utf-8-sig").split("\n"):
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
        chunks.append((resolved_vault / rel_path).read_text(encoding="utf-8-sig"))
    return "\n".join(chunks), source_paths
