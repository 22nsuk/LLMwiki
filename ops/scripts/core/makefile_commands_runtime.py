"""List the commands that Make may run for each target.

A target can be made in several ways: a condition has two sides, and a variable
that is set for one target also holds for what that target needs. Every way is
followed to its final command, and the values of two ways are never mixed. A
variable that a condition tests has either the value that the Makefile gives it at
that place, or one from the command line ("make MODE=fast") that holds throughout.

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
ASSIGNMENT_RE = re.compile(rf"(?:export\s+)*{_NAME}\s*{_OPERATOR}\s*(?P<value>.*)", re.DOTALL)
DEFINITION_RE = re.compile(rf"define\s+{_NAME}\s*{_OPERATOR}?")
CONDITION_RE = re.compile(r"(?P<side>else\s+)?if(?P<negated>n?)(?P<kind>eq|def)\b\s*(?P<test>.*)")
# The first comma that stands in no parentheses parts the two sides.
EQUALITY_RE = re.compile(r"\(((?:[^(),]|\([^()]*\))*),(.*)\)|(['\"])(.*)\3\s*(['\"])(.*)\5")
RULE_RE = re.compile(
    r"(?P<targets>(?:\$\([^()]*\)|\$[^(:=#]|[^:=#$])+)(?P<colons>::?)(?!=)(?P<rest>.*)", re.DOTALL
)
INCLUDE_RE = re.compile(r"(?P<optional>-|s)?include\s+(?P<paths>.+)")
EXPORT_RE = re.compile(r"(?:un)?export\s+(?P<names>.+)")
# Nothing here needs these, so they are not read: "TARGET: private NAME = value" for example.
NOT_READ_RE = re.compile(r"\s*(?:(?:private|override|undefine)\s|\$\((?:eval|foreach|call)\b)")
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


def _expanded_before(settings: Sequence[_Setting], sides: Sides) -> Iterator[tuple[Sides, bool]]:
    """Yield in each way whether a variable was last set with ":=", which "+=" then goes on with."""
    if not settings:
        yield sides, False
        return
    *earlier, last = settings
    for way, holds in _decide(sides, last.sides):
        yield from [(way, last.expanded)] if holds else _expanded_before(earlier, way)


class MakefileReader:
    """The rules and variables of a Makefile, with the sides that each depends on."""

    def __init__(self, vault: Path) -> None:
        self._vault = vault
        # The variables that conditions look at. Only reading the file tells which these are.
        self._tested: set[str] = set()
        self._testing = False
        known = None
        while known != self._tested:
            known = set(self._tested)
            self.rules: dict[str, list[_Rule]] = {}
            self.settings: dict[str, list[_Setting]] = {}
            # For each open condition: the ways to stand on this side, and on the sides after it.
            self._conditions: list[tuple[list[Sides], list[Sides]]] = []
            if (vault / "Makefile").is_file():
                self._read_file(vault / "Makefile")

    def _read_file(self, path: Path) -> None:
        lines = _logical_lines(path.read_text(encoding="utf-8-sig"))
        # What each statement left open for the recipe lines under it, the last one first.
        opened: list[tuple[list[_Rule], Sides]] = []
        for line in lines:
            text = _one_line(line)
            ways = self._conditions[-1][0] if self._conditions else [{}]
            if line.startswith("\t") and any(rules for rules, _sides in opened):
                for sides in ways:
                    self._add_recipe_line(line, sides, opened)
            # Blank lines, comments and conditions leave a rule open. All else ends it.
            elif text and not self._read_condition(text, ways):
                if DEFINITION_RE.fullmatch(text):
                    line = "\n".join([text, *takewhile(lambda part: _one_line(part) != "endef", lines)])
                for sides in ways:
                    rules = self._read_statement(line, text, sides)
                    if rules is None or CHANGES_RECIPES & (self.rules.keys() | self.settings.keys()):
                        where = path.relative_to(self._vault).as_posix()
                        raise ValueError(f"{where}: this check does not know how to read this line: {text}")
                    opened = [(rules, sides), *(opened if sides else [])]

    def _read_condition(self, text: str, ways: Iterable[Sides]) -> bool:
        if text == "endif":
            self._conditions.pop()
        elif text == "else":
            self._conditions.append((self._conditions.pop()[1], []))
        elif match := CONDITION_RE.fullmatch(text):
            on_side: dict[bool, list[Sides]] = {True: [], False: []}
            self._testing = True
            for before in self._conditions.pop()[1] if match["side"] else ways:
                for holds, sides in self._test(match["kind"], match["test"], before):
                    on_side[holds].append(sides)
            self._testing = False
            here = not match["negated"]
            self._conditions.append((on_side[here], on_side[not here]))
        else:
            return False
        return True

    def _test(self, kind: str, test: str, sides: Sides) -> Iterator[tuple[bool, Sides]]:
        """Yield the ways to decide a condition, and whether it holds."""
        if kind == "def":
            for held, way in self._values(test, (), sides):
                if held != f"$({test})":
                    yield bool(held), way
                    continue
                yield from ((not empty, last) for last, empty in _decide(way, {(held, ""): True}))
            return
        pieces = EQUALITY_RE.fullmatch(test)
        if pieces is None:
            raise ValueError(f"cannot read this condition of the Makefile: {test}")
        for first, way in self.expand(pieces[1] or pieces[4] or "", (), sides):
            for second, last in self.expand(pieces[2] or pieces[6] or "", (), way):
                tested, value = sorted((first.strip(), second.strip()), key=lambda side: "$" not in side)
                if tested == value or "$" not in tested:
                    yield tested == value, last
                    continue
                yield from ((equal, final) for final, equal in _decide(last, {(tested, value): True}))

    def _add_recipe_line(self, line: str, sides: Sides, opened: Sequence[tuple[list[_Rule], Sides]]) -> None:
        (rules, needed), *earlier = opened
        for way, holds in _decide(sides, needed):
            if holds:
                for rule in rules:
                    rule.recipe.append((line.replace("\\\n\t", "\\\n"), way))
            elif earlier:
                self._add_recipe_line(line, way, earlier)

    def _read_statement(self, line: str, text: str, sides: Sides) -> list[_Rule] | None:
        """Read a line that is no recipe. Return the rules that it opens, or None if it is not understood."""
        if definition := DEFINITION_RE.fullmatch(text):
            self._set(definition["name"], definition["operator"] or "=", line.partition("\n")[2], sides)
        elif assignment := ASSIGNMENT_RE.fullmatch(text):
            self._set(assignment["name"], assignment["operator"], assignment["value"], sides)
        elif exported := EXPORT_RE.fullmatch(text):
            # To Make a new name is empty from here on, so a "?=" below sets nothing.
            for name in exported["names"].split():
                self._set(name, "?:=", "", sides)
        elif included := INCLUDE_RE.fullmatch(text):
            for paths, way in self.expand(included["paths"], (), sides):
                if "$" in paths:
                    return None
                for path in paths.split():
                    self._include(path, way, optional=included["optional"] is not None)
        elif not PASSED_OVER_RE.fullmatch(text):
            return self._read_rule(line, sides)
        return []

    def _include(self, path: str, sides: Sides, *, optional: bool) -> None:
        found = sorted(self._vault.glob(path))
        if not found and not optional:
            raise FileNotFoundError(f"missing required Make include: {path}")
        self._conditions.append(([sides], []))
        for included in found:
            self._read_file(included)
        self._conditions.pop()

    def _read_rule(self, line: str, sides: Sides) -> list[_Rule] | None:
        rule = RULE_RE.match(line)
        if rule is None or NOT_READ_RE.match(rule["targets"]) or NOT_READ_RE.match(rule["rest"]):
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
        before = [setting for setting in settings if setting.target == target]
        for side, expanded in _expanded_before(before, sides) if operator == "+=" else [(sides, ":" in operator)]:
            ways = [(value, side)]
            if operator.startswith("?"):
                ways = [(value, way) for held, way in self._values(name, made_for, side) if held is None]
            elif operator == "!=":
                ways = [(f"$(shell {value})", side)]
            elif expanded:
                # Outside a recipe no target is made, so "$@" is empty.
                ways = [(_with_target(text, ""), way) for text, way in self.expand(value, made_for, side)]
            settings.extend(_Setting(text, way, target, operator == "+=", expanded) for text, way in ways)

    def _values(self, name: str, made_for: tuple[str, ...], sides: Sides) -> Iterator[tuple[str | None, Sides]]:
        """Yield what a variable holds in each way. One that is given and not known is "$(NAME)"."""
        if self._testing:
            self._tested.add(name)
        if name not in self._tested:
            yield from self._values_set(name, made_for, sides)
            return
        itself = f"$({name})"
        for way, given in _decide(sides, {(f"{itself} is given", ""): True}):
            if given:
                known = (value for (tested, value), holds in way.items() if holds and tested == itself)
                yield next((value for value in known if "$" not in value), itself), way
            else:
                yield from self._values_set(name, made_for, way)

    def _values_set(self, name: str, made_for: tuple[str, ...], sides: Sides) -> Iterator[tuple[str | None, Sides]]:
        """Yield what the Makefile sets a variable to, for all targets first and then for these."""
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
                for first, last in self.expand(line, made_for, way):
                    # The end of a line may decide what a given value at its start is.
                    text, _last = next(self.expand(first, made_for, last))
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
