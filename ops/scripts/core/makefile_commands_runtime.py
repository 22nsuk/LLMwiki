"""List the commands that Make may run for each target.

A target can be made in several ways: a condition has two sides, and a variable
that is set for one target also holds for what that target needs. Every way is
followed to its final command, and the values of two ways are never mixed.

"make -n" shows one way at a time, the one that its goal and variables select, so
it cannot list all of them. The tests compare the commands found here with those
that it prints for every goal and every side of the conditions.

Three things have no answer here and become a word such as "${PYTHON}": PYTHON,
whose value asks Make which interpreter there is, what Make itself provides, such
as MAKE, and functions other than "call". A statement that this reader does not
know is an error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import takewhile
from pathlib import Path

from .shell_command_runtime import python_starts

_OPERATOR = r"(?P<operator>:{1,3}=|[?+!]?=)"
_NAME = r"(?P<name>[^\s:#=?+!$]+)"
ASSIGNMENT_RE = re.compile(rf"(?:(?:export|override)\s+)*{_NAME}\s*{_OPERATOR}\s*(?P<value>.*)", re.DOTALL)
DEFINITION_RE = re.compile(rf"(?:override\s+)?define\s+{_NAME}\s*{_OPERATOR}?")
CONDITION_RE = re.compile(r"(?P<side>else\s+)?if(?P<negated>n?)(?P<kind>eq|def)\b\s*(?P<test>.*)")
EQUALITY_RE = re.compile(r"\((.*),(.*)\)|(['\"])(.*)\3\s*(['\"])(.*)\5")
RULE_RE = re.compile(
    r"(?P<targets>(?:\$\([^()]*\)|(?!\$\()[^:=#])+)(?P<colons>::?)(?!=)(?P<rest>.*)", re.DOTALL
)
INCLUDE_RE = re.compile(r"(?P<optional>-|s)?include\s+(?P<paths>.+)")
EXPORT_RE = re.compile(r"(?:un)?export\s+(?P<names>.+)")
# Statements that change no command.
PASSED_OVER_RE = re.compile(r"vpath\b.*|(?:un)?export|\$\((?:info|warning|error)\b.*", re.DOTALL)
# An odd number of backslashes at the end: the last one is not itself escaped.
CONTINUED_RE = re.compile(r"(?<!\\)(?:\\\\)*\\$")
LINE_BREAK_RE = re.compile(r"(?<!\\)((?:\\\\)*)\n")
# "$$", which is a "$" for the shell, "$(NAME)", "${NAME}", "$N" and "$(call NAME,...)".
REFERENCE_RE = re.compile(
    r"\$\$|\$\((?P<paren>[\w.-]+)\)|\$\{(?P<brace>[\w.-]+)\}|\$(?P<letter>\w)"
    r"|\$\(call\s+(?P<call>[\w.-]+)(?P<arguments>(?:,(?:[^()]|\$\([\w.-]+\))*)?)\)"
)
COMMA_RE = re.compile(r",(?![^()]*\))")
TARGET_RE = re.compile(r"\$\$|\$@|\$\(@\)")
DOLLAR_RE = re.compile(r"\$\$|\$(?P<opener>[({])(?P<word>[^\s(){}:,]*)|\$.")
# With one of these a recipe would have to be read in another way.
CHANGES_RECIPES = frozenset({".ONESHELL", ".RECIPEPREFIX", ".SECONDEXPANSION", ".SHELLFLAGS", "SHELL"})
LEFT_AS_WRITTEN = frozenset(
    {"PYTHON", "CURDIR", "MAKE", "MAKECMDGOALS", "MAKEFILE_LIST", "MAKEFLAGS", "MAKELEVEL", "SHELL"}
)

# Which side of which condition: {("$(MODE)", "fast"): True}.
Condition = tuple[str, str]
Sides = Mapping[Condition, bool]


def _logical_lines(text: str) -> Iterator[str]:
    """Yield the lines of a Makefile, with continued lines in one."""
    # Only a line feed ends a line for Make. splitlines() ends one at more characters.
    lines = iter(text.split("\n"))
    for line in lines:
        while CONTINUED_RE.search(line) and (following := next(lines, None)) is not None:
            line = f"{line}\n{following}"
        yield line


def _one_line(text: str) -> str:
    """Join a continued line and drop its comment, as Make does outside recipes."""
    joined = re.sub(r"\s*\\\n\s*", " ", text)
    return re.split(r"(?<!\\)#", joined, maxsplit=1)[0].strip().replace("\\#", "#")


def _side(sides: Sides, condition: Condition) -> bool | None:
    """Return the side that is chosen for a condition, or None while it is open."""
    if condition in sides:
        return sides[condition]
    tested, value = condition
    if "$" not in value and any(
        holds and other == tested and "$" not in its_value for (other, its_value), holds in sides.items()
    ):
        return False  # The same text cannot equal two values.
    return None


def _decide(sides: Sides, needed: Sides) -> Iterator[tuple[Sides, bool]]:
    """Yield the ways to choose what is open among the needed sides, and whether they all hold."""
    for condition, wanted in needed.items():
        chosen = _side(sides, condition)
        if chosen is None:
            yield {**sides, condition: not wanted}, False
            sides = {**sides, condition: wanted}
        elif chosen != wanted:
            yield sides, False
            return
    yield sides, True


@dataclass(frozen=True)
class _Setting:
    value: str
    sides: Sides
    target: str
    appends: bool
    expanded: bool


@dataclass(frozen=True)
class _Rule:
    needs: list[str]
    sides: Sides
    separate: bool
    recipe: list[tuple[str, Sides]] = field(default_factory=list)


class MakefileReader:
    """The rules and variables of a Makefile, with the sides that each depends on."""

    def __init__(self, vault: Path) -> None:
        self.rules: dict[str, list[_Rule]] = {}
        self.settings: dict[str, list[_Setting]] = {}
        # For each open condition: what has to hold on this side, and what on the sides after it.
        self._conditions: list[tuple[list[Sides], list[Sides]]] = []
        self._vault = vault
        if (vault / "Makefile").is_file():
            self._read_file(vault / "Makefile")

    def _read_file(self, path: Path) -> None:
        lines = _logical_lines(path.read_text(encoding="utf-8"))
        # What each statement left open for the recipe lines under it, the last one first.
        opened: list[tuple[list[_Rule], Sides]] = []
        for line in lines:
            text = _one_line(line)
            sides = self._sides_here()
            if line.startswith("\t") and any(rules for rules, _sides in opened):
                if sides is not None:
                    self._add_recipe_line(line, sides, opened)
            # Blank lines, comments and conditions leave a rule open. All else ends it.
            elif text and not self._read_condition(text) and sides is not None:
                rules = self._read_statement(line, text, sides, lines)
                if rules is None or CHANGES_RECIPES & (self.rules.keys() | self.settings.keys()):
                    where = path.relative_to(self._vault).as_posix()
                    raise ValueError(f"{where}: this check does not know how to read this line: {text}")
                opened = [(rules, sides), *(opened if sides else [])]

    def _sides_here(self) -> Sides | None:
        """Return the sides that this line stands on, or None where they exclude each other."""
        here: Sides = {}
        for needed in (sides for on_this_side, _later in self._conditions for sides in on_this_side):
            way = next((way for way, holds in _decide(here, needed) if holds), None)
            if way is None:
                return None
            here = way
        return here

    def _read_condition(self, text: str) -> bool:
        if text == "endif":
            self._conditions.pop()
        elif text == "else":
            later = self._conditions.pop()[1]
            self._conditions.append((later, later))
        elif match := CONDITION_RE.fullmatch(text):
            condition = (f"defined {match['test']}", "yes")
            if match["kind"] == "eq":
                pieces = EQUALITY_RE.fullmatch(match["test"])
                if pieces is None:
                    raise ValueError(f"cannot read this condition of the Makefile: {text}")
                tested, value = (piece.strip() for piece in (pieces[1] or pieces[4] or "", pieces[2] or pieces[6] or ""))
                condition = (tested, value) if "$" in tested else (value, tested)
            before = self._conditions.pop()[1] if match["side"] else []
            holds = not match["negated"]
            self._conditions.append(([*before, {condition: holds}], [*before, {condition: not holds}]))
        else:
            return False
        return True

    def _add_recipe_line(self, line: str, sides: Sides, opened: Sequence[tuple[list[_Rule], Sides]]) -> None:
        (rules, needed), *earlier = opened
        for way, holds in _decide(sides, needed):
            if holds:
                for rule in rules:
                    rule.recipe.append((line.replace("\\\n\t", "\\\n"), way))
            elif earlier:
                self._add_recipe_line(line, way, earlier)

    def _read_statement(self, line: str, text: str, sides: Sides, lines: Iterator[str]) -> list[_Rule] | None:
        """Read a line that is no recipe. Return the rules that it opens, or None if it is not understood."""
        if definition := DEFINITION_RE.fullmatch(text):
            body = takewhile(lambda part: _one_line(part) != "endef", lines)
            self._set(definition["name"], definition["operator"] or "=", "\n".join(body), sides)
        elif assignment := ASSIGNMENT_RE.fullmatch(text):
            self._set(assignment["name"], assignment["operator"], assignment["value"], sides)
        elif exported := EXPORT_RE.fullmatch(text):
            # To Make a new name is empty from here on, so a "?=" below sets nothing.
            for name in exported["names"].split():
                self._set(name, "?:=", "", sides)
        elif included := INCLUDE_RE.fullmatch(text):
            for paths, _way in self.expand(included["paths"], (), sides):
                if "$" in paths:
                    return None
                for path in paths.split():
                    self._include(path, optional=included["optional"] is not None)
        elif not PASSED_OVER_RE.fullmatch(text):
            return self._read_rule(line, sides)
        return []

    def _include(self, path: str, *, optional: bool) -> None:
        found = sorted(self._vault.glob(path))
        if not found and not optional:
            raise FileNotFoundError(f"missing required Make include: {path}")
        for included in found:
            self._read_file(included)

    def _read_rule(self, line: str, sides: Sides) -> list[_Rule] | None:
        rule = RULE_RE.match(line)
        if rule is None or rule["targets"].startswith(("private ", "undefine ", "$(eval", "$(foreach", "$(call")):
            return None
        own = ASSIGNMENT_RE.fullmatch(_one_line(rule["rest"]))
        inline = ";" in rule["rest"].split("#")[0]
        needs_text = "" if own else _one_line(rule["rest"].partition(";")[0] if inline else rule["rest"])
        opened: list[_Rule] = []
        for names, way in self.expand(_one_line(rule["targets"]), (), sides):
            if own and "%" in names:
                return None
            if own:
                for target in names.split():
                    self._set(own["name"], own["operator"], own["value"], way, target)
                continue
            for needs, last in self.expand(needs_text, (), way):
                for target in names.split():
                    read = _Rule(_needs_of(target, needs), last, rule["colons"] == "::")
                    self.rules.setdefault(target, []).append(read)
                    opened.append(read)
        if inline:
            for read in opened:
                read.recipe.append((rule["rest"].partition(";")[2], read.sides))
        return opened

    def _set(self, name: str, operator: str, value: str, sides: Sides, target: str = "") -> None:
        settings = self.settings.setdefault(name, [])
        made_for = (target,) if target else ()
        ways = [(value, sides)]
        same = [setting for setting in settings if setting.target == target]
        expanded = ":" in operator or (operator == "+=" and bool(same) and same[-1].expanded)
        if operator.startswith("?"):
            ways = [(value, way) for held, way in self._values(name, made_for, sides) if held is None]
        elif operator == "!=":
            ways = [(f"$(shell {value})", sides)]
        elif expanded:
            # Outside a recipe no target is made, so "$@" is empty.
            ways = [(_with_target(text, ""), way) for text, way in self.expand(value, made_for, sides)]
        settings.extend(_Setting(text, way, target, operator == "+=", expanded) for text, way in ways)

    def _values(self, name: str, made_for: tuple[str, ...], sides: Sides) -> Iterator[tuple[str | None, Sides]]:
        """Yield what a variable holds in each way, for all targets first and then for these."""
        every = self.settings.get(name, [])
        settings = [setting for target in ("", *made_for) for setting in every if setting.target == target]

        def after(place: int, held: str | None, sides: Sides) -> Iterator[tuple[str | None, Sides]]:
            if place == len(settings):
                yield held, sides
                return
            setting = settings[place]
            for way, holds in _decide(sides, setting.sides):
                now = held
                if holds:
                    now = f"{held} {setting.value}" if setting.appends and held is not None else setting.value
                yield from after(place + 1, now, way)

        return after(0, None, sides)

    def expand(
        self,
        text: str,
        made_for: tuple[str, ...],
        sides: Sides,
        *,
        arguments: Sequence[str] = (),
        inside: frozenset[str] = frozenset(),
    ) -> Iterator[tuple[str, Sides]]:
        """Yield a text with the variables in their places, once for each way."""
        for match in REFERENCE_RE.finditer(text):
            name = match["paren"] or match["brace"] or match["letter"] or match["call"]
            if name is None or name in LEFT_AS_WRITTEN or name in inside:
                continue
            values: Iterable[tuple[str | None, Sequence[str], Sides]]
            if name.isdigit():
                values = [((*arguments, *[""] * int(name))[int(name) - 1], (), sides)]
            elif match["call"]:
                given = COMMA_RE.sub("\0", match["arguments"])
                values = (
                    (held, listed.split("\0")[1:], way)
                    for listed, before in self.expand(given, made_for, sides, arguments=arguments, inside=inside)
                    for held, way in self._values(name, made_for, before)
                )
            else:
                values = ((held, arguments, way) for held, way in self._values(name, made_for, sides))
            for held, passed, way in values:
                ways = self.expand(held or "", made_for, way, arguments=passed, inside=inside | {name})
                for own, inner in [(held or "", way)] if name.isdigit() else ways:
                    for rest, last in self.expand(
                        text[match.end() :], made_for, inner, arguments=arguments, inside=inside
                    ):
                        yield text[: match.start()] + own + rest, last
            return
        yield text, sides

    def _ways(self) -> Iterator[tuple[str, tuple[str, ...], Sides]]:
        """Yield every target as a goal, and as a need of each target with variables of its own."""
        with_settings = {setting.target for settings in self.settings.values() for setting in settings}
        pending: list[tuple[str, tuple[str, ...], Sides]] = [(target, (), {}) for target in self.rules]
        seen = set()
        while pending:
            target, above, sides = pending.pop()
            made_for = (*above, target) if target in with_settings else above
            way = (target, made_for, frozenset(sides.items()))
            if way in seen or target in above:
                continue
            seen.add(way)
            yield target, made_for, sides
            for rule in self.rules[target] if made_for else ():
                for last, holds in _decide(sides, rule.sides):
                    if holds:
                        pending += [(need, made_for, last) for need in rule.needs if need in self.rules]

    def _recipe_lines(self, rules: Sequence[_Rule], sides: Sides) -> Iterator[tuple[str, Sides]]:
        """Yield the recipe lines of a target. Of several recipes Make takes the last."""
        if not rules:
            return
        *earlier, rule = rules
        without_recipe = []
        for way, holds in _decide(sides, rule.sides):
            open_ways = [way]
            for line, needed in rule.recipe if holds else ():
                yield from ((line, last) for last, there in _decide(way, needed) if there)
                open_ways = [last for one in open_ways for last, there in _decide(one, needed) if not there]
            without_recipe += [way] if rule.separate else open_ways
        for way in without_recipe:
            yield from self._recipe_lines(earlier, way)

    def commands(self) -> Iterator[tuple[str, str]]:
        """Yield each target with each command that Make may run for it."""
        found: dict[tuple[str, str], None] = {}
        for target, made_for, sides in self._ways():
            for line, way in self._recipe_lines(self.rules[target], sides):
                for text, _last in self.expand(line, made_for, way):
                    for command in LINE_BREAK_RE.sub("\\1\0", text).split("\0"):
                        # "@", "-" and "+" in front of a command speak to Make.
                        final = _as_the_shell_gets_it(_with_target(command.lstrip("\t @+-"), target))
                        if final:
                            found[target, final] = None
        yield from found


def _with_target(text: str, target: str) -> str:
    return TARGET_RE.sub(lambda match: "$$" if match[0] == "$$" else target, text)


def _as_the_shell_gets_it(text: str) -> str:
    """Turn "$$" into "$", and what only Make can answer into one word such as "${PYTHON}".

    The text inside a function is not for the shell: "$(info a; b)" runs no b.
    """
    pieces: list[str] = []
    place = 0
    while match := DOLLAR_RE.search(text, place):
        pieces.append(text[place : match.start()])
        place = match.end()
        if match[0] == "$$":
            pieces.append("$")
            continue
        pieces.append(f"${{{match['word'] or 'automatic'}}}")
        opener = match["opener"]
        depth = 1 if opener else 0
        while depth and place < len(text):
            depth += {opener: 1, {"(": ")", "{": "}"}[opener]: -1}.get(text[place], 0)
            place += 1
    return "".join([*pieces, text[place:]])


def _needs_of(target: str, needs: str) -> list[str]:
    """Return what a target needs. In "a.o b.o: %.o: %.c" that depends on its name."""
    pattern, separator, listed = needs.partition(":")
    if not separator:
        return needs.replace("|", " ").split()
    before, _, behind = pattern.strip().partition("%")
    stem = target.removeprefix(before).removesuffix(behind)
    return listed.replace("|", " ").replace("%", stem).split()


def makefile_commands(vault: Path) -> list[tuple[str, str]]:
    """Return each target of the Makefile with each command that Make may run for it."""
    return list(MakefileReader(vault.resolve()).commands())


def makefile_script_module_targets(vault: Path) -> dict[str, list[str]]:
    """Return the modules under ops/scripts that Make runs, with the targets that run them."""
    resolved_vault = vault.resolve()
    modules: dict[str, set[str]] = {}
    for target, command in makefile_commands(resolved_vault):
        for start in python_starts(command):
            module = start.module_run_in(resolved_vault)
            if module.startswith("ops.scripts."):
                modules.setdefault(module, set()).add(target)
    return {module: sorted(targets) for module, targets in sorted(modules.items())}
