from __future__ import annotations

import pytest

from ops.scripts.core.shell_command_runtime import PythonStart, python_starts

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

RUN = "python -m ops.x"
CODE = "import ops.x"
HERE = "<<'END'\n{}\nEND\n"


@pytest.mark.parametrize(
    "text",
    [
        "$(PYTHON) -m ops.x --check",
        '"$PYTHON" -m "ops.x"',
        ".venv/bin/python3.12 -I -X dev -m ops.x",
        "python -Im ops.x",
        "python \\\n  -m \\\n  ops.x",
        "python ops/x.py",
        # After, inside or behind another command.
        f"echo start; {RUN}",
        f"echo $((1+2)) && {RUN} | tee log",
        f'echo "$({RUN})"',
        f'echo "$$({RUN})"',
        f"echo `{RUN}`",
        f"diff <({RUN}) expected",
        f'if {RUN}; then echo "it\'s ok"; fi',
        f"for item in a b; do {RUN} $item; done",
        f"case $1 in all) {RUN};; esac",
        "check() { " + RUN + "; }",
        f"X=1 env Y=2 timeout --signal=KILL 10m {RUN}",
        f"ls | xargs -n1 {RUN}",
        f"$(shell {RUN})",
        f"python -m runner --lock a -- {RUN}",
        # In a shell of its own.
        f"bash -euo pipefail -c '{RUN}'",
        f"bash {HERE.format(RUN)}",
        f'eval "{RUN}"',
        f"cat {HERE.format('text')}{RUN}",
    ],
)
def test_a_module_that_a_command_runs_is_found(text: str) -> None:
    assert PythonStart(module="ops.x") in list(python_starts(text))


@pytest.mark.parametrize(
    "text",
    [
        f"python -c '{CODE}'",
        f'python3 -Ic "{CODE}"',
        f"python {HERE.format(CODE)}",
        f"python -I - {HERE.format(CODE)}",
        f"python - <<-END\n{CODE}\n\tEND\n",
    ],
)
def test_code_that_python_is_given_is_found(text: str) -> None:
    assert list(python_starts(text)) == [PythonStart(code=CODE)]


@pytest.mark.parametrize(
    "text",
    [
        f"echo {RUN}",
        f'echo "first; {RUN}"',
        f"echo '$({RUN})'",
        f"echo $(date) {RUN}",
        f"echo \\\n  {RUN}",
        f'printf "%s\\n" "{RUN}"',
        f"X=1 env Y=2 echo {RUN}",
        f'if true; then echo "{RUN}"; fi',
        f"(echo {RUN})",
        f"$(info {RUN})",
        f"true # {RUN}",
        f": {RUN}",
        f"grep -c '{CODE}' notes",
        f'test "$(cat log)" = "{RUN}"',
        f"bash -c 'echo {RUN}'",
        f"cat {HERE.format(RUN)}",
        f"cat > example.py {HERE.format(CODE)}",
        f"bash script.sh {HERE.format(RUN)}",
        f"echo 'never closed {RUN}",
    ],
)
def test_text_that_is_only_shown_written_or_searched_for_starts_nothing(text: str) -> None:
    assert list(python_starts(text)) == []


def test_input_of_a_python_file_is_not_code() -> None:
    assert list(python_starts(f"python tool.py {HERE.format(CODE)}")) == [PythonStart(module="tool")]
