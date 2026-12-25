"""Find the Python that a shell text starts.

Only a command that is recognized counts: a Python interpreter, or one behind a
wrapper such as ``env``. Text that a command prints, writes to a file or searches
for starts nothing, whatever it says. A form that is not recognized here is left
out, so a check built on this asks about it instead of passing it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

HERE_DOCUMENT_RE = re.compile(r"""<<-?[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([^\s;&|<>()'"]+))""")
# "python3.12", "$(PYTHON)", "${PYTHON}" and paths that end like these.
PYTHON_RE = re.compile(r"python[\d.]*(?:\.exe)?[)}]*$", re.IGNORECASE)
SHELL_RE = re.compile(r"(?:^|/)(?:ba|da|z)?sh$")
SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{"})
# Commands that run the command in their arguments; "shell" is the Make function.
WRAPPERS = frozenset({"command", "env", "exec", "nice", "nohup", "run", "shell", "sudo", "time", "timeout", "uv", "xargs"})
WRAPPER_OPTION_RE = re.compile(r"-.*|\d+[smhd]?|[A-Za-z_]\w*=.*", re.DOTALL)
ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*\+?=.*", re.DOTALL)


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
        while self.index < len(self.text):
            char = self.text[self.index]
            if self.text.startswith("\\\n", self.index):
                self.index += 2
            elif char == closer:
                break
            elif char == "#" and word is None:
                end = self.text.find("\n", self.index)
                self.index = len(self.text) if end < 0 else end
            elif char not in " \t\n;&|()<>":
                word = (word or "") + self._piece(quoted=False)
            else:
                if word is not None:
                    command.words.append(word)
                    word = None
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
        if char == "`" or self.text.startswith("$(", start):
            self.index = start + (1 if char == "`" else 2)
            self.read_until("`" if char == "`" else ")")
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


def _started_words(words: list[str]) -> list[str]:
    """Drop what stands before the command that a list of words really starts."""
    rest = list(words)
    while rest and (rest[0] in SHELL_KEYWORDS or ASSIGNMENT_RE.fullmatch(rest[0])):
        rest.pop(0)
    while rest and rest[0] in WRAPPERS:
        rest.pop(0)
        while rest and WRAPPER_OPTION_RE.fullmatch(rest[0]):
            rest.pop(0)
    return rest


@dataclass(frozen=True)
class PythonStart:
    """One start of Python: a module by name, or the code it is given."""

    module: str = ""
    code: str = ""


def _python_start(arguments: list[str], here_document: str) -> PythonStart:
    rest = list(arguments)
    while rest and rest[0].startswith("-") and rest[0] != "-":
        option = rest.pop(0)
        if re.fullmatch(r"-[A-Za-z]*m", option):
            return PythonStart(module=rest[0] if rest else "")
        if re.fullmatch(r"-[A-Za-z]*c", option):
            return PythonStart(code=rest[0] if rest else "")
        if option in {"-X", "-W"} and rest:
            rest.pop(0)
    if not rest or rest[0] == "-":
        return PythonStart(code=here_document)
    return PythonStart(module=rest[0].removeprefix("./").removesuffix(".py").replace("/", "."))


def _shell_text(arguments: list[str], here_document: str) -> str:
    rest = list(arguments)
    while rest and rest[0].startswith(("-", "+")):
        option = rest.pop(0)
        if re.fullmatch(r"-[a-z]*c", option):
            return rest[0] if rest else ""
        if re.fullmatch(r"[-+][a-z]*o", option) and rest:
            rest.pop(0)
    return "" if rest else here_document


def _starts_of(words: list[str], here_document: str) -> Iterator[PythonStart]:
    words = _started_words(words)
    if not words:
        return
    if PYTHON_RE.search(words[0]):
        yield _python_start(words[1:], here_document)
        if "--" in words:
            # "python -m runner --option -- python -m job": the runner starts the rest.
            yield from _starts_of(words[words.index("--") + 1 :], "")
    elif words[0] == "eval":
        yield from python_starts(" ".join(words[1:]))
    elif SHELL_RE.search(words[0]):
        yield from python_starts(_shell_text(words[1:], here_document))


def python_starts(text: str) -> Iterator[PythonStart]:
    """Yield every start of Python in a shell text, through nested shells too."""
    reader = _ShellReader(text)
    reader.read_until("")
    for command in reader.commands:
        yield from _starts_of(command.words, command.here_document)
