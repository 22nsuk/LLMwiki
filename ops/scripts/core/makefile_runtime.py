from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import takewhile
from pathlib import Path

from .shell_command_runtime import python_starts

INCLUDE_RE = re.compile(r"^(?P<optional>-)?include\s+(?P<paths>.+)$")
VARIABLE_ASSIGNMENT_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9_.-]+)\s*(?P<operator>\?=|:=|\+=|=)\s*(?P<value>.*)$"
)
VARIABLE_REFERENCE_RE = re.compile(
    r"\$\((?P<paren>[A-Za-z0-9_.-]+)\)|\$\{(?P<brace>[A-Za-z0-9_.-]+)\}"
)
_OPERATOR = r"(?P<operator>:{1,3}=|[?+!]?=)"
ASSIGNMENT_RE = re.compile(
    rf"(?:(?:export|override|private)\s+)*(?P<name>[^\s:#=?+!]+)\s*{_OPERATOR}\s*(?P<value>.*)",
    re.DOTALL,
)
DEFINITION_RE = re.compile(
    rf"(?:override\s+)?define\s+(?P<name>[^\s:#=?+!]+)\s*{_OPERATOR}?"
)
RULE_RE = re.compile(r"(?P<targets>[^:=#]+?)\s*::?(?!=)(?P<rest>.*)", re.DOTALL)
# An odd number of backslashes at the end: the last one is not itself escaped.
CONTINUED_RE = re.compile(r"(?<!\\)(?:\\\\)*\\$")
# "$(NAME)", "${NAME}" and "$(call NAME,...)".
REFERENCE_RE = re.compile(
    r"\$\((?P<paren>[\w.-]+)\)|\$\{(?P<brace>[\w.-]+)\}|\$\(call\s+(?P<call>[\w.-]+)[^()]*\)"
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
        for line in path.read_text(encoding="utf-8").split("\n"):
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


def _logical_lines(vault: Path) -> Iterator[str]:
    """Yield the lines of the Makefile and what it includes, with continued lines in one."""
    if not (vault / "Makefile").is_file():
        return
    for path in makefile_source_paths(vault):
        # Only a line feed ends a line for Make. splitlines() ends one at more characters.
        lines = iter((vault / path).read_text(encoding="utf-8").split("\n"))
        for line in lines:
            while (
                CONTINUED_RE.search(line)
                and (following := next(lines, None)) is not None
            ):
                line = f"{line}\n{following}"
            yield line


def _one_line(text: str) -> str:
    """Join a continued line and drop its comment, as Make does outside recipes."""
    joined = re.sub(r"\s*\\\n\s*", " ", text)
    return re.split(r"(?<!\\)#", joined, maxsplit=1)[0].strip().replace("\\#", "#")


class MakefileReader:
    """Read the recipes and variables of every side of every condition.

    "make -p" prints what Make itself read, but only the sides that hold, and a
    module that another side runs is in use too. The tests compare this reading
    with that print, so a rule of Make that is missing here fails there.
    """

    def __init__(self, vault: Path) -> None:
        self.recipes: list[tuple[list[str], str]] = []
        self.values: dict[str, list[str]] = {}
        self.values_for_targets: dict[str, list[str]] = {}
        # The targets of the rule above a condition, and those that its sides leave open.
        self._conditions: list[tuple[list[str], list[str]]] = []
        self._lines = _logical_lines(vault)
        targets: list[str] = []
        for line in self._lines:
            if line.startswith("\t") and targets:
                self.recipes.append((targets, line.replace("\\\n\t", "\\\n")))
                continue
            text = _one_line(line)
            word = text.split(maxsplit=1)[0] if text else ""
            # Blank lines, comments and conditions leave the rule above open. All else ends it.
            if word in {"ifeq", "ifneq", "ifdef", "ifndef"}:
                self._conditions.append((targets, targets))
            elif word == "else":
                above, sides = self._conditions.pop()
                self._conditions.append((above, [*sides, *targets]))
                targets = above
            elif word == "endif":
                _above, sides = self._conditions.pop()
                targets = list(dict.fromkeys([*sides, *targets]))
            elif text:
                targets = self._read_statement(line, text)

    def _read_statement(self, line: str, text: str) -> list[str]:
        """Read a line that is no recipe and return the targets of the rule that it opens."""
        if definition := DEFINITION_RE.fullmatch(text):
            body = takewhile(lambda part: _one_line(part) != "endef", self._lines)
            self._set(
                definition["name"], definition["operator"] or "=", "\n".join(body)
            )
        elif assignment := ASSIGNMENT_RE.fullmatch(text):
            self._set(assignment["name"], assignment["operator"], assignment["value"])
        elif rule := RULE_RE.match(line):
            targets = _one_line(rule["targets"]).split()
            if own := ASSIGNMENT_RE.fullmatch(_one_line(rule["rest"])):
                self.values_for_targets.setdefault(own["name"], []).append(own["value"])
                return []
            if ";" in rule["rest"].split("#")[0]:
                self.recipes.append((targets, rule["rest"].partition(";")[2]))
            return targets
        return []

    def _set(self, name: str, operator: str, value: str) -> None:
        earlier = self.values.get(name, [])
        if operator == "?=" and earlier and not self._conditions:
            return
        new = (
            [f"{one} {value}" for one in earlier] or [value]
            if operator == "+="
            else [value]
        )
        self.values[name] = [*earlier, *new] if self._conditions else new

    def readings(self, text: str) -> set[str]:
        """Put the values of variables in their places, once for each value that they may have.

        PYTHON stays: its value asks Make which interpreter there is.
        """

        choices = {
            name: [*self.values.get(name, []), *self.values_for_targets.get(name, [])]
            for name in self.values | self.values_for_targets
        }

        def with_values(part: str, choice: int, expanding: frozenset[str]) -> str:
            def value(match: re.Match[str]) -> str:
                name = match["paren"] or match["brace"] or match["call"]
                values = choices.get(name)
                if name == "PYTHON" or name in expanding or not values:
                    return match[0]
                return with_values(
                    values[min(choice, len(values) - 1)], choice, expanding | {name}
                )

            return REFERENCE_RE.sub(value, part)

        most = max(map(len, choices.values()), default=1)
        return {with_values(text, choice, frozenset()) for choice in range(most)}


def makefile_recipes(vault: Path) -> Iterator[tuple[list[str], str]]:
    """Yield the shell text of every recipe line with the targets it belongs to."""
    reader = MakefileReader(vault.resolve())
    for targets, recipe in reader.recipes:
        for text in sorted(reader.readings(recipe)):
            # "@", "-" and "+" in front of a recipe line speak to Make.
            yield targets, text.lstrip("\t @+-")


def makefile_script_module_targets(vault: Path) -> dict[str, list[str]]:
    modules: dict[str, set[str]] = {}
    for targets, command in makefile_recipes(vault):
        for start in python_starts(command):
            if start.module.startswith("ops.scripts."):
                modules.setdefault(start.module, set()).update(targets)
    return {module: sorted(targets) for module, targets in sorted(modules.items())}
