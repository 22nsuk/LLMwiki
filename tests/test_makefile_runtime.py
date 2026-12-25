from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ops.scripts.core.makefile_runtime import (
    MakefileReader,
    makefile_script_module_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKE = shutil.which("make")

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

EVERY_KIND_OF_LINE = r"""
TOOL = ops.scripts.first # a comment
FLAGS = --one \
  --two
FLAGS += --three
define BODY
	echo of the body
	$(PYTHON) -m ops.scripts.second
endef # a comment
export SHOWN = x:y\#z
commented:
# a comment

  # an indented comment
	$(PYTHON) -m $(TOOL)

	echo two \
	  three
	# a comment for the shell
	echo a backslash \\
	echo and the next line

several names: | commented ; echo beside the names # for the shell
	$(call BODY,x)
twice:: commented
	echo once
twice:: several
	echo again
own: TOOL = ops.scripts.third
own: LATER = for one
own:
	$(PYTHON) -m $(TOOL)
only: commented # a comment ; echo no recipe
LATER ?= for all
	INDENTED = 2
%.o: %.c
	echo $@
continued \
  below: only \
  own
	echo continued
beside: ; @echo beside
last:
include mk/more.mk
"""


def _what_make_reads(vault: Path) -> tuple[set[tuple[str, str]], dict[str, str]]:
    """Return the recipe lines and the variables that Make prints after reading the Makefile."""
    if MAKE is None:
        pytest.skip("make is not installed")
    printed = subprocess.run(
        [MAKE, "-pRrq", "-f", "Makefile", "no-such-target"],
        cwd=vault,
        env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    ).stdout
    variables, _, rules = printed.partition("\n# Implicit Rules\n")
    recipes: set[tuple[str, str]] = set()
    target = ""
    for line in re.findall(r"(?:[^\\\n]|\\.)+", rules, re.DOTALL):
        if line.startswith("\t"):
            recipes.add((target, line.replace("\\\n\t", "\\\n").strip()))
        elif not line.startswith("#"):
            target = re.split(r"::?(?: |$)", line, maxsplit=1)[0]
    values = re.findall(
        r"^# makefile \(from .*\)\n(?:define )?(\S+)(?: = (.*)|\n([^#]*?)\nendef)$",
        variables,
        re.MULTILINE,
    )
    assert recipes and values
    return recipes, {name: (value or lines).strip() for name, value, lines in values}


def _what_is_read_here(
    vault: Path,
) -> tuple[set[tuple[str, str]], dict[str, list[str]]]:
    reader = MakefileReader(vault)
    recipes = {
        (target, text.strip()) for targets, text in reader.recipes for target in targets
    }
    return recipes, reader.values


def _values_read_otherwise(
    values: dict[str, str], values_here: dict[str, list[str]]
) -> dict[str, str]:
    return {
        name: value
        for name, value in values.items()
        if value not in {one.strip() for one in values_here.get(name, [])}
    }


def test_every_kind_of_line_is_read_as_make_reads_it(tmp_path: Path) -> None:
    (tmp_path / "mk").mkdir()
    (tmp_path / "mk" / "more.mk").write_text("more:\n\techo more\n", encoding="utf-8")
    # Python's splitlines() ends a line at each of these characters. Make does not.
    separated = "separated:\n# note\u2028other: x\n\techo a\x0bb\x0cc\x85d\u2028e\n"
    (tmp_path / "Makefile").write_text(EVERY_KIND_OF_LINE + separated, encoding="utf-8")

    recipes, values = _what_make_reads(tmp_path)
    recipes_here, values_here = _what_is_read_here(tmp_path)

    assert recipes_here == recipes
    assert _values_read_otherwise(values, values_here) == {}


def test_all_that_make_reads_from_the_makefile_of_this_repository_is_read() -> None:
    recipes, values = _what_make_reads(REPO_ROOT)
    recipes_here, values_here = _what_is_read_here(REPO_ROOT)

    assert recipes - recipes_here == set()
    assert _values_read_otherwise(values, values_here) == {}


def test_a_comment_or_a_blank_line_does_not_part_a_recipe_from_its_target(
    tmp_path: Path,
) -> None:
    (tmp_path / "Makefile").write_text(
        "report:\n# why\n\n\t$(PYTHON) -m ops.scripts.report\n", encoding="utf-8"
    )

    assert makefile_script_module_targets(tmp_path) == {
        "ops.scripts.report": ["report"]
    }


def test_every_side_of_a_condition_is_read(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "ifeq ($(MODE),one)\n"
        "TOOL = ops.scripts.one\n"
        "else ifeq ($(MODE:x=y),two)\n"
        "TOOL = ops.scripts.two\n"
        "else\n"
        "TOOL = ops.scripts.three\n"
        "endif\n"
        "report:\n"
        "ifdef EXTRA\n"
        "extra:\n"
        "\t$(PYTHON) -m ops.scripts.extra\n"
        "endif\n"
        "\t$(PYTHON) -m $(TOOL)\n",
        encoding="utf-8",
    )

    assert makefile_script_module_targets(tmp_path) == {
        "ops.scripts.extra": ["extra"],
        "ops.scripts.one": ["extra", "report"],
        "ops.scripts.three": ["extra", "report"],
        "ops.scripts.two": ["extra", "report"],
    }
