from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from ops.scripts.core.shell_command_runtime import (
    COMMAND_RUNNERS,
    PythonStart,
    python_starts,
)

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

RUN = "python -m ops.x"
CODE = "import ops.x"
HERE = "<<'END'\n{}\nEND\n"


def _started_by_bash(text: str, folder: Path) -> str:
    """Run the text with a Python that only writes down what it is given."""
    if os.name != "posix":
        pytest.skip("needs bash")
    log = folder / "started"
    log.touch()
    for name in ("bin/python", ".venv/bin/python3.12"):
        python = folder / name
        python.parent.mkdir(parents=True)
        python.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\n', encoding="utf-8")
        python.chmod(0o755)
    subprocess.run(
        # The argument and the last line reach the case and the function in the texts.
        ["bash", "-c", f"{text}\ncheck", "bash", "all"],
        cwd=folder,
        env={
            "PATH": f"{folder / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "PYTHON": "python",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
    )
    return log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text",
    [
        "${PYTHON} -m ops.x --check",
        '"$PYTHON" -m "ops.x"',
        ".venv/bin/python3.12 -I -X dev -m ops.x",
        "python -Im ops.x",
        "python \\\n  -m \\\n  ops.x",
        "python ops/x.py",
        # After, inside or behind another command.
        f"echo start; {RUN}",
        f"echo $((1+2)) && {RUN} | tee log",
        f'echo "$({RUN})"',
        f"echo `{RUN}`",
        f"diff <({RUN}) expected",
        f'if {RUN}; then echo "it\'s ok"; fi',
        f"for item in a b; do {RUN} $item; done",
        f"case $1 in all) {RUN};; esac",
        f"echo \"$(case $1 in python) ;; (a | all) {RUN};; esac)\"",
        f"case $1 in x) ;; all) echo $(case $1 in all) ;; esac); {RUN} ;; esac",
        "echo ${NONE:-$(" + RUN + ")}",
        "check() { " + RUN + "; }",
        "if true; then function run { " + RUN + "; }; run; fi",
        "function check { " + RUN + "; }",
        f"time {RUN}",
        f'cat <<< "text"\n{RUN}',
        f"steps=(one 'two )' # )\n three); {RUN}",
        f'steps=(one "$({RUN})")',
        f"steps+=(<(echo) <({RUN}))",
        f"steps=() {RUN}",
        f"X=1 Y='a b' {RUN}",
        f"cat {HERE.format('text')}{RUN}",
        # The word behind a redirection is no argument, wherever the redirection stands.
        "python > y.py -m ops.x",
        "> y.py python -m ops.x",
        "python -m ops.x >> y.py 2>&1",
        "python 2>&1 -m ops.x",
        "python &> /dev/null -m ops.x",
        "python 3< /dev/null -m 4>&1 ops.x",
        f"echo $((1 << 2)); {RUN}",
        f"echo $((1 + $({RUN} > /dev/null; echo 1)))",
        f"(({RUN}); true)",
        f"echo $'it\\'s'; {RUN}",
        f"echo `echo \\`{RUN}\\``",
        f'echo "`{RUN} \\"a b\\"`"',
        f'echo "${{x:-"}}"}}"; {RUN}',
        f"a[1]=x {RUN}",
        # Without a quote in its delimiter a here-document is no text.
        f"cat <<END\n$({RUN})\nEND\n",
        f"cat <<-END\n\t'`{RUN}`'\n\tEND\n",
        f"cat <<END\none \\\nEND\n$({RUN})\nEND\n",
        f"cat <<END | cat; {RUN}\ntext\nEND\n",
        f"cat <<-'END'\n\ttext\n\tEND\n{RUN}",
    ],
)
def test_a_module_that_a_command_runs_is_found(text: str, tmp_path: Path) -> None:
    assert {"ops.x", "ops/x.py"} & {start.module or start.file for start in python_starts(text)}
    assert re.search(r"m ops\.x|ops/x\.py", _started_by_bash(text, tmp_path))


@pytest.mark.parametrize(
    "text",
    [
        f"python -c '{CODE}'",
        f'python3 -Ic "{CODE}"',
        f"python {HERE.format(CODE)}",
        f"python -I - {HERE.format(CODE)}",
        f"python - <<-END\n{CODE}\n\tEND\n",
        f"python - <<< '{CODE}'",
        f"<<'END' python > log -\n{CODE}\nEND\n",
        # The last one is the input. Another number is another file.
        f"python - <<A <<'B'\none\nA\n{CODE}\nB\n",
        f"python <<A 3<<'B'\n{CODE}\nA\ntwo\nB\n",
    ],
)
def test_code_that_python_is_given_is_found(text: str) -> None:
    assert [start.code for start in python_starts(text)] == [CODE]


@pytest.mark.parametrize(
    "text",
    [
        f"echo {RUN}",
        f'echo "first; {RUN}"',
        f"echo '$({RUN})'",
        f"echo $(date) {RUN}",
        f"echo $(({RUN}))",
        f"echo \\\n  {RUN}",
        f'printf "%s\\n" "{RUN}"',
        f"X=1 env Y=2 echo {RUN}",
        f'if true; then echo "{RUN}"; fi',
        f"(echo {RUN})",
        f"steps=({RUN}); printf '%s\\n' \"${{steps[@]}}\"",
        f"steps+=(\n  echo\n  {RUN} # )\n)",
        f"declare -a steps=(<(echo) {RUN})",
        f"cat <<< '{RUN}'",
        "echo ${NONE:-one; " + RUN + " two}",
        f"steps=($(case $1 in all) echo;; esac) {RUN})",
        f"$(info {RUN})",
        f"true # {RUN}",
        f": {RUN}",
        f"grep -c '{CODE}' notes",
        f'test "$(cat log)" = "{RUN}"',
        f"bash -c 'echo {RUN}'",
        f"cat {HERE.format(RUN)}",
        # Only "<<-" ends at a delimiter behind tabs, and any quote makes the lines text.
        f"cat <<'END'\n\tEND\n{RUN}\nEND\n",
        f"cat <<END\n\tEND\n{RUN}\nEND\n",
        f"cat <<\\END\n$({RUN})\nEND\n",
        f"cat <<E'ND'\n$({RUN})\nEND\n",
        f"cat <<END\n\\$({RUN})\nEND\n",
        f"cat <<END\none \\\nEND\n{RUN}\nEND\n",
        f"cat > example.py {HERE.format(CODE)}",
        f"echo > {RUN}",
        f"bash script.sh {HERE.format(RUN)}",
        f"echo 'never closed {RUN}",
    ],
)
def test_text_that_is_only_shown_written_or_searched_for_starts_nothing(
    text: str, tmp_path: Path
) -> None:
    assert list(python_starts(text)) == []
    assert _started_by_bash(text, tmp_path) == ""


@pytest.mark.parametrize(
    "text",
    [
        # The program that gets these words decides what they are.
        f"python tool.py {RUN}",
        f"python -m tool -- {RUN}",
        f"python -c 'print(1)' {RUN}",
        "python -c 'print(1)' -m ops.x",
        f"env Y=2 {RUN}",
        f"timeout 10m {RUN}",
        f"xargs -n1 {RUN}",
        f"command -v {RUN}",
        f"bash -c '{RUN}'",
        f"bash {HERE.format(RUN)}",
        f'eval "{RUN}"',
        f"$(shell {RUN})",
        # Python answers and stops.
        "python --version -m ops.x",
        "python -h -m ops.x",
        "not-python -m ops.x",
    ],
)
def test_what_another_program_does_with_its_arguments_is_not_guessed(text: str) -> None:
    assert PythonStart(module="ops.x") not in list(python_starts(text))


@pytest.mark.parametrize("runner", sorted(COMMAND_RUNNERS))
def test_the_goal_runner_runs_the_command_behind_the_dashes(runner: str) -> None:
    is_file = runner.endswith(".py")
    assert list(python_starts(f"python {'' if is_file else '-m '}{runner} --lock a -- {RUN}")) == [
        PythonStart(file=runner) if is_file else PythonStart(module=runner),
        PythonStart(module="ops.x"),
    ]


def test_deep_nesting_does_not_double_the_time_at_each_level() -> None:
    text = RUN
    for _ in range(40):
        text = f"echo $(({text}); true)"

    assert list(python_starts(text)) == [PythonStart(module="ops.x")]


def test_input_of_a_python_file_is_not_code() -> None:
    assert list(python_starts(f"python tool.py {HERE.format(CODE)}")) == [PythonStart(file="tool.py")]


def test_a_name_may_be_an_alias_and_a_file_has_to_be_there(tmp_path: Path) -> None:
    (tmp_path / "ops").mkdir()
    (tmp_path / "ops" / "x.py").touch()

    def module(text: str) -> str:
        return next(python_starts(text)).module_run_in(tmp_path)

    def file(text: str, directory: str = "") -> Path | None:
        return next(python_starts(text)).file_run_in(tmp_path, directory)

    assert module("python -m ops.alias") == "ops.alias"
    assert module("python ./ops/x.py") == "ops.x"
    assert module("python ops/alias.py") == ""
    assert file("python x.py", "ops") == tmp_path / "ops" / "x.py"
    assert file("python ops/x.py", "ops") is None
    assert file("python ../x.py") is None
    assert file("python -m ops.alias") is None


@pytest.mark.parametrize(
    ("command", "searches"),
    [
        ("python -m x", True),
        ("python -X importtime -W ignore::ImportWarning -m x", True),
        ("python -Im x", False),
        ("python -P -m x", False),
        ("python -I x.py", False),
        ("python -Pc 'import x'", False),
        ("cd ops && python -c 'import x'", False),
        ("if cd ops; then python -m x; fi", False),
        ("X=1 builtin cd ops; python -m x", False),
        ("(cd ops; echo $(python -m x))", False),
        # A subshell takes its directory with it, and each side of a pipe is one.
        ("(cd ops); python -m x", True),
        ("echo $(cd ops) `cd ops`; python -m x", True),
        ("cd ops | cat; python -m x", True),
        ("cd ops & python -m x", True),
        ("cd $(python -m x)", True),
    ],
)
def test_it_is_said_whether_python_searches_its_folder(command: str, searches: bool) -> None:
    assert [start.searches_its_folder for start in python_starts(command)] == [searches]


def test_behind_a_change_of_directory_a_path_names_no_file() -> None:
    text = "python first.py; (cd ops && python x.py); python last.py"
    assert list(python_starts(text)) == [PythonStart(file="first.py"), PythonStart(file="last.py")]
