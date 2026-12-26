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
as MAKE, and functions other than "call". Space is kept as Make keeps it, since "$(NAME)_x" is two
words when the value of NAME ends in a space. A statement that this reader does not
know is an error.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .shell_command_runtime import python_starts

# White space for Make. Python also counts other characters as such, a no-break space for example.
SPACE = " \t\n\v\f\r"
WORD_RE = re.compile(r"\S+", re.ASCII)
_OPERATOR = r"(?P<operator>:{1,3}=|[?+!]?=)"
_NAME = r"(?P<name>[^\s:#=?+!$]+)"
ASSIGNMENT_RE = re.compile(rf"\s*(?:export\s+)*{_NAME}\s*{_OPERATOR}\s*(?P<value>.*)", re.ASCII | re.DOTALL)
# A line of a definition that opens or ends one, unless a tab comes first.
DEFINITION_LEVEL_RE = re.compile(r"(?!\t)\s*(?P<word>define|endef)(?![^ \t])", re.ASCII)
DEFINITION_RE = re.compile(rf"define\s+{_NAME}\s*{_OPERATOR}?", re.ASCII)
CONDITION_RE = re.compile(r"(?P<side>else\s+)?if(?P<negated>n?)(?P<kind>eq|def)\b\s*(?P<test>.*)", re.ASCII)
# The first comma that stands in no parentheses parts the two sides.
EQUALITY_RE = re.compile(r"\(((?:[^(),]|\([^()]*\))*),(.*)\)|(['\"])(.*)\3\s*(['\"])(.*)\5", re.ASCII)
INCLUDE_RE = re.compile(r"(?P<optional>-|s)?include\s+(?P<paths>.+)", re.ASCII)
EXPORT_RE = re.compile(r"(?:un)?export\s+(?P<names>.+)", re.ASCII)
# Nothing here needs these, so they are not read: "TARGET: private NAME = value" for example.
NOT_READ_RE = re.compile(r"\s*(?:(?:private|override|undefine)\s|\$\((?:eval|foreach|call)\b)")
# Statements that change no command.
PASSED_OVER_RE = re.compile(r"vpath\b.*|(?:un)?export|\$\((?:info|warning|error)\b.*", re.DOTALL)
# An odd number of backslashes at the end: the last one is not itself escaped.
CONTINUED_RE = re.compile(r"(?<!\\)(?:\\\\)*\\\Z")
CONTINUATION_RE = re.compile(r"(?:(?<![ \t])[ \t]+|(?<!\\)(?P<slashes>(?:\\\\)*))(?:\\\n[ \t]*)+")
LINE_BREAK_RE = re.compile(r"(?<!\\)((?:\\\\)*)\n")
# "$(NAME)", "${NAME}", "$N" and "$(call NAME,...)".
REFERENCE_RE = re.compile(
    r"\$\((?P<paren>[\w.-]+)\)|\$\{(?P<brace>[\w.-]+)\}|\$(?P<letter>\w)"
    r"|\$\(call\s+(?P<call>[\w.-]+)\s*(?:,(?P<arguments>.*))?\)",
    re.ASCII | re.DOTALL,
)
TARGET_RE = re.compile(r"\$\$|\$@|\$\(@\)")
# What "+=" adds for one target goes behind the expanded value, with a space unless that is empty.
JOINT = "\1"
REFERENCE_WORD_RE = re.compile(r"\$[({]([^\s(){}:,]+)")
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


def _parts(text: str) -> Iterator[tuple[str, str]]:
    """Yield each reference, such as "$(NAME)", "$N" or "$$", behind the text in front of it, and then the rest."""
    place = 0
    while (start := text.find("$", place)) >= 0:
        opener = text[start + 1 : start + 2]
        closer = {"(": ")", "{": "}"}.get(opener)
        end = start + 2
        depth = 1 if closer else 0
        while depth and end < len(text):
            depth += {opener: 1, closer: -1}.get(text[end], 0)
            end += 1
        yield text[place:start], text[start:end]
        place = end
    yield text[place:], ""


def _cut(text: str, stops: str) -> tuple[str, str]:
    """Part a text in front of the first of these characters that is neither in a reference nor escaped.

    In front of such a character two backslashes stand for one, and a single one escapes it.
    """
    kept: list[str] = []
    place = 0
    for before, reference in _parts(text):
        done = 0
        for match in re.finditer(rf"(?<!\\)(?P<slashes>\\*)[{stops}]", before):
            pairs, escaped = divmod(len(match["slashes"]), 2)
            kept.append(before[done : match.start()] + "\\" * pairs)
            if not escaped:
                return "".join(kept), text[place + match.end() - 1 :]
            done = match.end() - 1
        kept += [before[done:], reference]
        place += len(before) + len(reference)
    return "".join(kept), ""


def _may_be(text: str, value: str) -> bool:
    """Tell whether a text could be this value, with anything in the place of its references."""
    pattern = ".*".join(re.escape(before) for before, _reference in _parts(text))
    return re.fullmatch(pattern, value, re.DOTALL) is not None


def _joined(text: str) -> str:
    """Join a continued line, as Make does outside recipes."""
    return CONTINUATION_RE.sub(lambda match: (match["slashes"] or "")[::2] + " ", text)


def _with_references_in_one_line(recipe: str) -> str:
    """Join a recipe line where it is continued inside a reference. Elsewhere the shell joins it."""
    return "".join(before + _joined(reference) for before, reference in _parts(recipe))


def _definition(first: str, lines: Iterator[str]) -> str:
    """Return a definition up to its "endef". The definitions inside it are a part of its text."""
    taken = [first]
    depth = 1
    for line in lines:
        if level := DEFINITION_LEVEL_RE.match(line):
            depth += 1 if level["word"] == "define" else -1
        if not depth:
            break
        taken.append(_joined(line))
    return "\n".join(taken)


def _one_line(text: str) -> str:
    """Join a continued line and drop its comment.

    Space in front of the comment stays, since it belongs to the value of a variable.
    """
    return _cut(_joined(text), "#")[0]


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


def _arguments(text: str) -> list[str]:
    """Part the arguments of a function at the commas that stand in no parentheses."""
    arguments = [""]
    depth = 0
    for character in text:
        depth += {"(": 1, ")": -1}.get(character, 0)
        if character == "," and not depth:
            arguments.append("")
        else:
            arguments[-1] += character
    return arguments


def _own_values(settings: Iterable[_Setting], sides: Sides) -> list[tuple[str | None, bool, Sides]]:
    """Return what the settings of one target make of a variable, and whether that is only added to its value."""
    ways: list[tuple[str | None, bool, Sides]] = [(None, False, sides)]
    for setting in settings:
        after = []
        for held, adds, before in ways:
            for way, holds in _decide(before, setting.sides):
                if not holds:
                    after.append((held, adds, way))
                elif setting.appends:
                    after.append((" ".join(filter(None, [held, setting.value])), adds or held is None, way))
                else:
                    after.append((setting.value, False, way))
        ways = after
    return ways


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
        lines = _logical_lines(path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n"))
        # What each statement left open for the recipe lines under it, the last one first.
        opened: list[tuple[list[_Rule], Sides]] = []
        for line in lines:
            text = _one_line(line).strip(SPACE)
            ways = self._conditions[-1][0] if self._conditions else [{}]
            if line.startswith("\t") and any(rules for rules, _sides in opened):
                for sides in ways:
                    self._add_recipe_line(line, sides, opened)
            # Blank lines, comments and conditions leave a rule open. All else ends it.
            elif text and not self._read_condition(text, ways):
                if DEFINITION_RE.fullmatch(text):
                    line = _definition(text, lines)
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
            for text, before in self.expand(test, (), sides):
                name = text.strip(SPACE)
                if "$" in name:  # A given value that is not known names a variable, set or not.
                    yield from ((is_set, last) for last, is_set in _decide(before, {(f"{name} is set", ""): True}))
                    continue
                for held, given_or_set in self._values(name, (), before):
                    if held is None or "$" not in held:
                        yield bool(held), given_or_set
                        continue
                    # The text of a variable set with "=" counts as it is written. A given value and one
                    # set with ":=" are final: where they hold what only Make can answer, that may be empty.
                    for way, expanded in _expanded_before(self.settings.get(name, []), given_or_set):
                        if expanded or held == f"$({name})":
                            yield from ((not empty, last) for last, empty in _decide(way, {(held, ""): True}))
                        else:
                            yield True, way
            return
        pieces = EQUALITY_RE.fullmatch(test)
        if pieces is None:
            raise ValueError(f"cannot read this condition of the Makefile: {test}")
        # Only the space around the comma does not count.
        sides_as_written = (pieces[4], pieces[6]) if pieces[1] is None else (pieces[1].rstrip(SPACE), pieces[2].lstrip(SPACE))
        for first, way in self.expand(sides_as_written[0], (), sides):
            for second, last in self.expand(sides_as_written[1], (), way):
                tested, value = sorted((first, second), key=lambda side: "$" not in side)
                if tested == value or ("$" not in value and not _may_be(tested, value)):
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
        elif assignment := ASSIGNMENT_RE.fullmatch(_one_line(line)):
            self._set(assignment["name"], assignment["operator"], assignment["value"], sides)
        elif exported := EXPORT_RE.fullmatch(text):
            # To Make a new name is empty from here on, so a "?=" below sets nothing.
            for name in WORD_RE.findall(exported["names"]):
                self._set(name, "?:=", "", sides)
        elif included := INCLUDE_RE.fullmatch(text):
            for paths, way in self.expand(included["paths"], (), sides):
                if "$" in paths:
                    return None
                for path in WORD_RE.findall(paths):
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
        # The recipe behind a ";" is for the shell, with its comments. A comment in front holds no recipe.
        statement, inline = _cut(line, ";#")
        targets, needs_text = _cut(_joined(statement), ":=")
        if not needs_text.startswith(":") or NOT_READ_RE.match(targets):
            return None
        separate = needs_text.startswith("::")
        needs_text = needs_text.lstrip(":")
        if needs_text.startswith("=") or NOT_READ_RE.match(needs_text):
            return None
        own = ASSIGNMENT_RE.fullmatch(needs_text + (_joined(inline) if inline.startswith(";") else ""))
        opened: list[_Rule] = []
        for names, way in self.expand(targets, (), sides):
            if own and "%" in names:
                return None
            if own:
                for target in WORD_RE.findall(names):
                    self._set(own["name"], own["operator"], own["value"], way, target)
                continue
            for needs, last in self.expand(needs_text, (), way):
                for target in WORD_RE.findall(names):
                    read = _Rule(_needs_of(target, needs), last, separate)
                    self.rules.setdefault(target, []).append(read)
                    opened.append(read)
        if inline.startswith(";"):
            for read in opened:
                read.recipe.append((inline[1:].replace("\\\n\t", "\\\n"), read.sides))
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
        ways: list[tuple[str | None, Sides]] = [(None, sides)]
        for target in ("", *made_for):
            settings = [setting for setting in self.settings.get(name, []) if setting.target == target]
            ways = [
                (held if own is None else f"{held}{JOINT}{own}" if adds and held else own, way)
                for held, before in ways
                for own, adds, way in _own_values(settings, before)
            ]
        yield from ways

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
        ways = [("", sides)]
        for before, reference in _parts(text):
            ways = [
                (done + before + own, last)
                for done, way in ways
                for own, last in self._expand_reference(reference, made_for, way, arguments, inside)
            ]
        yield from ways

    def _expand_reference(
        self, reference: str, made_for: tuple[str, ...], sides: Sides, arguments: Sequence[str], inside: frozenset[str]
    ) -> Iterator[tuple[str, Sides]]:
        match = REFERENCE_RE.fullmatch(reference)
        name: str = next(filter(None, match.group("paren", "brace", "letter", "call"))) if match else ""
        if match is None and "$" in reference[2:]:
            # The variables in what only Make can answer still tell one such text from another.
            for held, way in self.expand(reference[2:-1], made_for, sides, arguments=arguments, inside=inside):
                yield reference[:2] + held + reference[-1], way
        elif match is None or name in LEFT_AS_WRITTEN or name in inside:
            yield reference, sides
        elif name.isdigit():
            yield (*arguments, *[""] * (int(name) + 1))[int(name)], sides
        else:
            given = [(tuple(arguments), sides)]
            if match["call"]:
                # The first argument is the name of the called variable itself.
                listed = "\0".join([name, *_arguments(match["arguments"] or "")])
                ways = self.expand(listed, made_for, sides, arguments=arguments, inside=inside)
                given = [(tuple(passed.split("\0")), way) for passed, way in ways]
            for passed_on, before in given:
                for value, way in self._values(name, made_for, before):
                    inner = self.expand(value or "", made_for, way, arguments=passed_on, inside=inside | {name})
                    yield from ((own.lstrip(JOINT).replace(JOINT, " "), last) for own, last in inner)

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
                for first, last in self.expand(_with_references_in_one_line(line), made_for, way):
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
    for before, reference in _parts(text):
        pieces.append(before)
        if reference == "$$":
            pieces.append("$")
        elif reference:
            word = REFERENCE_WORD_RE.match(reference)
            pieces.append(f"${{{word[1] if word else 'automatic'}}}")
    return "".join(pieces)


def _needs_of(target: str, needs: str) -> list[str]:
    """Return what a target needs. In "a.o b.o: %.o: %.c" that depends on its name."""
    pattern, separator, listed = needs.partition(":")
    if not separator:
        return WORD_RE.findall(needs.replace("|", " "))
    before, _, behind = pattern.strip(SPACE).partition("%")
    stem = target.removeprefix(before).removesuffix(behind)
    return WORD_RE.findall(listed.replace("|", " ").replace("%", stem))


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
