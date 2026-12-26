"""Find the Python that a shell text starts.

Only one form counts: a command that is Python itself. What other commands do
with their arguments and input is not guessed, so Python behind ``env``, in
``bash -c`` or in the arguments of a script counts for nothing, and a check built
on this asks about the module instead of passing it. The same goes for a file that
is run behind ``cd``. Whether a command is ever reached, behind a condition for
example, is not read.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

HERE_DOCUMENT_RE = re.compile(r"""<<-?[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([^\s;&|<>()'"]+))""")
# "python3.12", also at the end of a path, "$PYTHON", "${PYTHON}" and "${{matrix.python}}".
PYTHON_RE = re.compile(r"(?:.*[/\\])?python[\d.]*(?:\.exe)?|\$\{{0,2}[\w.]*(?:python|PYTHON)\}*")
# Options after which Python still runs what follows, unlike "--version".
PYTHON_OPTION_RE = re.compile(r"-[bBdEiIOPqsSuvx]+|-[WX].+")
SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "time", "function", "!", "{"})
ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*\+?=.*", re.DOTALL)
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
class ShellCommand:
    words: list[str] = field(default_factory=list)
    here_document: str = ""


class _ShellReader:
    """Split a shell text into commands, those in command substitutions included.

    A substitution stays in its word as it is written.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self.index = 0
        self.commands: list[ShellCommand] = []
        self.awaited: list[tuple[str, ShellCommand]] = []

    def read_until(self, closer: str) -> None:
        command = self._new_command()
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
            elif char not in " \t\n;&|()<>":
                word = (word or "") + self._piece(quoted=False)
            elif char == "(" and word and ARRAY_NAME_RE.fullmatch(word):
                word += self._array()
            else:
                if word is not None:
                    command.words.append(word)
                    word = None
                    if command.words[-3:-2] == ["case"] and command.words[-1] == "in":
                        cases.append(True)
                        command = self._new_command()
                    elif command.words == ["esac"] and cases:
                        cases.pop()
                if self.text.startswith((";;", ";&"), self.index) and cases:
                    cases[-1] = True
                if self.text.startswith("<<<", self.index):  # The next word is the input.
                    self.index += 3
                    continue
                here = HERE_DOCUMENT_RE.match(self.text, self.index)
                if here:
                    self.awaited.append((next(name for name in here.groups() if name is not None), command))
                    self.index = here.end()
                    continue
                redirected = self.text[self.index - 1 : self.index] in ("<", ">")
                self.index += 1
                if char == "(":
                    self.read_until(")")
                elif char == "\n":
                    self._read_here_documents()
                if char in "\n;&|)" or (char == "(" and not redirected):
                    command = self._new_command()
        if word is not None:
            command.words.append(word)
        self.index += 1

    def _array(self) -> str:
        """Pass over the values of an array. They are words, whatever they say, unless substituted."""
        start = self.index
        self.index += 1
        while self.index < len(self.text) and self.text[self.index] != ")":
            if self.text[self.index] == "#" and self.text[self.index - 1] in "( \t\n":
                end = self.text.find("\n", self.index)
                self.index = len(self.text) if end < 0 else end
            elif self.text[self.index] == "(":  # Behind "<" or ">".
                self.index += 1
                self.read_until(")")
            else:
                self._piece(quoted=False)
        self.index += 1
        return self.text[start : self.index]

    def _new_command(self) -> ShellCommand:
        self.commands.append(ShellCommand())
        return self.commands[-1]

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
        if char == '"' and not quoted:
            pieces = []
            while self.index < len(self.text) and self.text[self.index] != '"':
                pieces.append(self._piece(quoted=True))
            self.index += 1
            return "".join(pieces)
        if self.text.startswith("${", start):
            self.index += 1
            while self.index < len(self.text) and self.text[self.index] != "}":
                self._piece(quoted=quoted)
            self.index += 1
            return self.text[start : self.index]
        if char == "`" or self.text.startswith("$(", start):
            self.index = start + (1 if char == "`" else 2)
            before = len(self.commands)
            self.read_until("`" if char == "`" else ")")
            if self.text.startswith("$((", start):
                del self.commands[before:]  # Arithmetic.
            return self.text[start : self.index]
        return char

    def _read_here_documents(self) -> None:
        for delimiter, command in self.awaited:
            lines = []
            while self.index < len(self.text):
                end = self.text.find("\n", self.index)
                end = len(self.text) if end < 0 else end
                line = self.text[self.index : end]
                self.index = end + 1
                if line.lstrip("\t") == delimiter:
                    break
                lines.append(line)
            command.here_document = "\n".join(lines)
        self.awaited.clear()


@dataclass(frozen=True)
class PythonStart:
    """One start of Python: a module by name, a file, or the code it is given."""

    module: str = ""
    file: str = ""
    code: str = ""

    def module_run_in(self, vault: Path) -> str:
        """Return the name of the module that runs, as "-m" has it or as the file is called.

        A name may be an import alias.
        """
        path = self.file_run_in(vault)
        return ".".join(path.relative_to(vault).with_suffix("").parts) if path else self.module

    def file_run_in(self, vault: Path, directory: str = "") -> Path | None:
        """Return the file of the vault that runs. It has to be there."""
        path = (vault / directory / self.file).resolve()
        return path if self.file and path.is_file() and path.is_relative_to(vault) else None


def _python_start(arguments: list[str], here_document: str) -> PythonStart | None:
    rest = list(arguments)
    while rest and rest[0].startswith("-") and rest[0] != "-":
        option = rest.pop(0)
        if re.fullmatch(r"-[bBdEiIOPqsSuvx]*m", option):
            return PythonStart(module=rest[0]) if rest else None
        if re.fullmatch(r"-[bBdEiIOPqsSuvx]*c", option):
            return PythonStart(code=rest[0]) if rest else None
        if option in {"-X", "-W"} and rest:
            rest.pop(0)
        elif not PYTHON_OPTION_RE.fullmatch(option):
            return None
    if not rest or rest[0] == "-":
        return PythonStart(code=here_document)
    return PythonStart(file=rest[0])


def _starts_of(words: list[str], here_document: str) -> Iterator[PythonStart]:
    first = 0
    while first < len(words) and (words[first] in SHELL_KEYWORDS or ASSIGNMENT_RE.fullmatch(words[first])):
        first += 2 if words[first] == "function" else 1  # Its name.
    if first >= len(words) or not PYTHON_RE.fullmatch(words[first]):
        return
    arguments = words[first + 1 :]
    start = _python_start(arguments, here_document)
    if start is None:
        return
    yield start
    if (start.module or start.file.removeprefix("./")) in COMMAND_RUNNERS and "--" in arguments:
        yield from _starts_of(arguments[arguments.index("--") + 1 :], "")


def python_starts(text: str) -> Iterator[PythonStart]:
    """Yield every start of Python in a shell text."""
    reader = _ShellReader(text)
    reader.read_until("")
    moved = False
    for command in reader.commands:
        # Behind "cd" it is not known which file a path names.
        yield from (start for start in _starts_of(command.words, command.here_document) if not (moved and start.file))
        moved = moved or command.words[:1] in (["cd"], ["pushd"])
