"""Find the Python that a shell text starts.

Only one form counts: a command that is Python itself. What other commands do
with their arguments and input is not guessed, so Python behind ``env``, in
``bash -c`` or in the arguments of a script counts for nothing, and a check built
on this asks about the module instead of passing it. The same goes for a file that
is run behind ``cd``, also behind a group in braces or a loop with a ``cd`` in it
that has a subshell only because it is piped or in the background. Whether a
command is ever reached, behind a condition for example, is not read.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from itertools import count
from pathlib import Path

# "python3.12", also at the end of a path, "$PYTHON", "${PYTHON}" and "${{matrix.python}}".
PYTHON_RE = re.compile(r"(?:.*[/\\])?python[\d.]*(?:\.exe)?|\$\{{0,2}[\w.]*(?:python|PYTHON)\}*")
# Options after which Python still runs what follows, unlike "--version".
PYTHON_OPTION_RE = re.compile(r"-[bBdEiIOPqsSuvx]+|-[WX].+")
SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "time", "function", "!", "{"})
WORD_ENDS = " \t\n;&|()<>"
# A redirection up to the word behind it, with the number of what it redirects. "<(" is none.
REDIRECTION_RE = re.compile(r"(\d+|\{\w+\})?(<<<|<<-?|<>|<&|>&|>>|>\||[<>](?!\())|&>>?")
BACKQUOTED_RE = re.compile(r"`((?:[^`\\]|\\.)*)", re.DOTALL)
ANSI_QUOTED_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL)
# An odd number of backslashes at the end.
CONTINUED_LINE_RE = re.compile(r"(?<!\\)(?:\\\\)*\\\Z")
ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=.*", re.DOTALL)
ARRAY_NAME_RE = re.compile(r"[A-Za-z_]\w*\+?=")
# The one script here that runs the command behind "--" in its arguments.
COMMAND_RUNNERS = frozenset(
    {
        "ops.scripts.goal_runtime_runner",
        "ops.scripts.mechanism.goal_runtime_runner",
        "ops/scripts/mechanism/goal_runtime_runner.py",
    }
)


@dataclass
class _Redirection:
    operator: str
    # What a here-document or a here-string says. What is in a file is not known.
    text: str = ""
    delimiter: str = ""
    # With a quote in the delimiter the lines are text. Without one, substitutions in them run.
    is_quoted: bool = False


@dataclass
class ShellCommand:
    words: list[str] = field(default_factory=list)
    # The subshells around it, "(...)" and substitutions. What "cd" does in one ends with it.
    subshells: tuple[int, ...] = ()
    # Beside a "|" or in front of a "&" a single command has a subshell of its own.
    is_apart: bool = False
    input: _Redirection | None = None
    unfinished: _Redirection | None = None

    def redirect(self, operator: str, number: str) -> _Redirection:
        self.unfinished = _Redirection(operator)
        if number == "0" or (not number and operator.startswith("<")):
            self.input = self.unfinished
        return self.unfinished

    def take(self, word: str) -> None:
        """Take the next word, which belongs to the redirection before it, if there is one."""
        if self.unfinished is None:
            self.words.append(word)
        elif self.unfinished.operator == "<<<":
            self.unfinished.text = word
        self.unfinished = None


class _ShellReader:
    """Split a shell text into commands, those in command substitutions included.

    They come in the order in which they end, so a substitution comes before the
    command that it is a part of, where it stays in its word as it is written.
    """

    def __init__(self, text: str, subshells: tuple[int, ...] = (), numbers: Iterator[int] | None = None) -> None:
        self.text = text
        self.index = 0
        self.subshells = subshells
        self.numbers = numbers or count()
        self.commands: list[ShellCommand] = []
        self.awaited: list[_Redirection] = []
        # Where "((" turned out to be no arithmetic. Asked again at every level, the time would double.
        self.not_arithmetic: set[int] = set()

    def read_until(self, closer: str) -> None:
        command = ShellCommand(subshells=self.subshells)
        word: str | None = None
        # For each open "case", whether a pattern comes next. The ")" behind one closes nothing.
        cases: list[bool] = []
        while self.index < len(self.text):
            char = self.text[self.index]
            if self.text.startswith("\\\n", self.index):
                self.index += 2
            elif char in "()" and cases and cases[-1] and word != "esac":
                self.index += 1
                cases[-1] = char == "("
                command.words.clear()
                word = None
            elif char == closer:
                break
            elif char == "#" and word is None:
                end = self.text.find("\n", self.index)
                self.index = len(self.text) if end < 0 else end
            elif (word is None or char in WORD_ENDS) and (found := REDIRECTION_RE.match(self.text, self.index)):
                if word is not None:
                    command.take(word)
                    word = None
                self.index = found.end()
                redirection = command.redirect(found[2] or found[0], found[1] or "")
                if redirection.operator in {"<<", "<<-"}:
                    self._read_delimiter(redirection)
                    command.unfinished = None
            elif char not in WORD_ENDS or self.text.startswith(("<(", ">("), self.index):
                word = (word or "") + self._piece(quoted=False)
            elif char == "(" and word and ARRAY_NAME_RE.fullmatch(word):
                word += self._array()
            else:
                if word is not None:
                    command.take(word)
                    word = None
                    if command.words[-3:-2] == ["case"] and command.words[-1] == "in":
                        cases.append(True)
                        command = self._next(command)
                    elif command.words == ["esac"] and cases:
                        cases.pop()
                if self.text.startswith((";;", ";&"), self.index) and cases:
                    cases[-1] = True
                before = self.text[max(self.index - 1, 0) : self.index]
                if not self._pass_arithmetic():
                    self.index += 1
                    if char == "(":
                        self._read_subshell()
                    elif char == "\n":
                        self._read_here_documents()
                if char in "\n;&|()":
                    is_single = char in "&|" and char not in (before, self.text[self.index : self.index + 1])
                    command.is_apart = command.is_apart or is_single
                    command = self._next(command)
                    command.is_apart = is_single and char == "|"
        if word is not None:
            command.take(word)
        self.commands.append(command)
        self.index += 1

    def _read_subshell(self) -> None:
        outside = self.subshells
        self.subshells = (*outside, next(self.numbers))
        self.read_until(")")
        self.subshells = outside

    def _next(self, command: ShellCommand) -> ShellCommand:
        self.commands.append(command)
        return ShellCommand(subshells=self.subshells)

    def _array(self) -> str:
        """Pass over the values of an array. They are words, whatever they say, unless substituted."""
        start = self.index
        self.index += 1
        while self.index < len(self.text) and self.text[self.index] != ")":
            if self.text[self.index] == "#" and self.text[self.index - 1] in "( \t\n":
                end = self.text.find("\n", self.index)
                self.index = len(self.text) if end < 0 else end
            else:
                self._piece(quoted=False)
        self.index += 1
        return self.text[start : self.index]

    def _pass_arithmetic(self) -> bool:
        """Pass over "((1 + 1))", where only substitutions run. "((a); b)" is no arithmetic."""
        start, before, depth = self.index, len(self.commands), 0
        if start in self.not_arithmetic or not self.text.startswith("((", start):
            return False
        while self.index < len(self.text):
            char = self.text[self.index]
            if char not in "()":
                self._piece(quoted=True)
                continue
            self.index += 1
            depth += 1 if char == "(" else -1
            if not depth:
                return True
            if depth == 1 and self.index > start + 1 and self.text[self.index : self.index + 1] != ")":
                break
        self.index = start
        self.not_arithmetic.add(start)
        del self.commands[before:]
        return False

    def _piece(self, *, quoted: bool) -> str:
        start = self.index
        char = self.text[start]
        self.index += 1
        if char == "\\":
            self.index += 1
            escaped = self.text[start + 1 : self.index]
            return "" if escaped == "\n" else escaped if not quoted or escaped in '"\\$`' else char + escaped
        if char == "'" and not quoted:
            end = self.text.find("'", self.index)
            end = len(self.text) if end < 0 else end
            self.index = end + 1
            return self.text[start + 1 : end]
        if (ansi := ANSI_QUOTED_RE.match(self.text, start)) and not quoted:
            self.index = ansi.end()
            return ansi[1]
        if char == '"' and not quoted:
            pieces = []
            while self.index < len(self.text) and self.text[self.index] != '"':
                pieces.append(self._piece(quoted=True))
            self.index += 1
            return "".join(pieces)
        if self.text.startswith("${", start):
            self.index += 1
            while self.index < len(self.text) and self.text[self.index] != "}":
                self._piece(quoted=quoted and self.text[self.index] != '"')  # Which opens a string here.
            self.index += 1
            return self.text[start : self.index]
        if found := BACKQUOTED_RE.match(self.text, start):
            # A backslash gives the text inside its own backquotes.
            text = re.sub(r'\\([`\\$"])' if quoted else r"\\([`\\$])", r"\1", found[1])
            inside = _ShellReader(text, (*self.subshells, next(self.numbers)), self.numbers)
            inside.read_until("")
            self.commands.extend(inside.commands)
            self.index = found.end() + 1
            return self.text[start : self.index]
        if self.text.startswith("(", self.index) and (char == "$" or (char in "<>" and not quoted)):
            if char != "$" or not self._pass_arithmetic():
                self.index += 1
                self._read_subshell()
            return self.text[start : self.index]
        return char

    def _read_delimiter(self, document: _Redirection) -> None:
        while self.text.startswith((" ", "\t"), self.index):
            self.index += 1
        start = self.index
        while self.index < len(self.text) and self.text[self.index] not in WORD_ENDS:
            document.delimiter += self._piece(quoted=False)
        document.is_quoted = any(char in self.text[start : self.index].replace("\\\n", "") for char in "'\"\\")
        self.awaited.append(document)

    def _line(self) -> str:
        end = self.text.find("\n", self.index)
        end = len(self.text) if end < 0 else end
        line = self.text[self.index : end]
        self.index = end + 1
        return line

    def _read_here_documents(self) -> None:
        for document in self.awaited:
            lines = []
            while self.index < len(self.text):
                line = self._line()
                while not document.is_quoted and CONTINUED_LINE_RE.search(line) and self.index < len(self.text):
                    line = line[:-1] + self._line()
                if document.operator == "<<-":  # Also in front of the delimiter.
                    line = line.lstrip("\t")
                if line == document.delimiter:
                    break
                lines.append(line)
            document.text = "\n".join(lines)
            if not document.is_quoted:
                body = _ShellReader(document.text, self.subshells, self.numbers)
                while body.index < len(body.text):
                    body._piece(quoted=True)
                self.commands.extend(body.commands)
        self.awaited.clear()


@dataclass(frozen=True)
class PythonStart:
    """One start of Python: a module by name, a file, or the code it is given."""

    module: str = ""
    file: str = ""
    code: str = ""
    # Whether Python looks for modules in the folder it starts in, or in that of its script.
    # Not with "-I" or "-P". Behind "cd" that folder is not known, so nothing is found in it.
    searches_its_folder: bool = True

    def module_run_in(self, vault: Path) -> str:
        """Return the name of the module that runs, as "-m" has it or as the file is called.

        A name may be an import alias.
        """
        path = self.file_run_in(vault)
        return ".".join(path.relative_to(vault).with_suffix("").parts) if path else self.module

    def file_run_in(self, vault: Path, directory: str | Path = "") -> Path | None:
        """Return the file of the vault that runs. It has to be there."""
        path = (vault / directory / self.file).resolve()
        return path if self.file and path.is_file() and path.is_relative_to(vault) else None


def _python_start(arguments: list[str], text: str) -> PythonStart | None:
    rest = list(arguments)
    searches = True
    while rest and rest[0].startswith("-") and rest[0] != "-":
        option = rest.pop(0)
        searches = searches and (option[:2] in {"-X", "-W"} or not set("IP") & set(option))
        if re.fullmatch(r"-[bBdEiIOPqsSuvx]*m", option):
            return PythonStart(module=rest[0], searches_its_folder=searches) if rest else None
        if re.fullmatch(r"-[bBdEiIOPqsSuvx]*c", option):
            return PythonStart(code=rest[0], searches_its_folder=searches) if rest else None
        if option in {"-X", "-W"} and rest:
            rest.pop(0)
        elif not PYTHON_OPTION_RE.fullmatch(option):
            return None
    if not rest or rest[0] == "-":
        return PythonStart(code=text, searches_its_folder=searches)
    return PythonStart(file=rest[0], searches_its_folder=searches)


def _program(words: list[str]) -> list[str]:
    """Return the program that a command runs and its arguments."""
    first = 0
    while first < len(words) and (words[first] in SHELL_KEYWORDS or ASSIGNMENT_RE.fullmatch(words[first])):
        first += 2 if words[first] == "function" else 1  # Its name.
    return words[first:]


def _starts_of(words: list[str], text: str) -> Iterator[PythonStart]:
    program = _program(words)
    if not program or not PYTHON_RE.fullmatch(program[0]):
        return
    arguments = program[1:]
    start = _python_start(arguments, text)
    if start is None:
        return
    yield start
    if (start.module or start.file.removeprefix("./")) in COMMAND_RUNNERS and "--" in arguments:
        yield from _starts_of(arguments[arguments.index("--") + 1 :], "")


def python_starts(text: str) -> Iterator[PythonStart]:
    """Yield every start of Python in a shell text."""
    reader = _ShellReader(text)
    reader.read_until("")
    moved: set[tuple[int, ...]] = set()  # The subshells in which the directory is no longer known.
    for command in reader.commands:
        is_moved = any(command.subshells[:depth] in moved for depth in range(len(command.subshells) + 1))
        for start in _starts_of(command.words, command.input.text if command.input else ""):
            if not is_moved:
                yield start
            elif not start.file:  # Behind "cd" it is not known which file a path names.
                yield replace(start, searches_its_folder=False)
        program = [word for word in _program(command.words) if word not in {"builtin", "command"}]
        if program[:1] in (["cd"], ["pushd"], ["popd"]) and not command.is_apart:
            moved.add(command.subshells)
