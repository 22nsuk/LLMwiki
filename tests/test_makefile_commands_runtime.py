from __future__ import annotations

import os
import re
import shutil
import subprocess
from itertools import product
from pathlib import Path

import pytest

from ops.scripts.core.makefile_commands_runtime import (
    MakefileReader,
    makefile_commands,
    makefile_script_module_targets,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MAKE = shutil.which("make")

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

# Each command says "$@", so that it shows which target it was made for.
EVERY_KIND_OF_LINE = r"""
TOOL = first # a comment
FLAGS = --one \
  --two
FLAGS += --three
NOW := $(TOOL)
define BODY
	@echo $@ body $(1)
	-$(PYTHON) $@ $(TOOL) $(2)
endef # a comment
export SHOWN = x:y\#z
export NAMED
NAMED ?= never
commented:
# a comment

  # an indented comment
	$(PYTHON) $@ $(TOOL) $(FLAGS) $$(date) $(SHOWN) $(NAMED) $(NOTHING)

	echo $@ two \
	  three
	# a comment for the shell
	echo $@ a backslash \\
	echo $@ and the next line

several names: | commented ; echo $@ beside the names # for the shell
	$(call BODY,$(TOOL),b c)
twice:: commented
	echo $@ once
twice:: several
	echo $@ again
replaced:
	echo $@ the first recipe
replaced:
	echo $@ the second recipe
own: TOOL = third
own: LATER = for one
own: FLAGS += --four
own: commented needed
	$(PYTHON) $@ $(TOOL) $(LATER) $(FLAGS) $(NOW)
needed: deeper
	echo $@ $(TOOL)
deeper:
	echo $@ $(TOOL) $(LATER)
other: TOOL = fourth
other: needed; @echo $@ $(TOOL)
only: commented # a comment ; echo no recipe
LATER ?= for all
TOOL ?= never
	INDENTED = 2
continued \
  below: only \
  own
	echo $@ continued
a.x b.x: %.x: %.y needed
	echo $@ static
a.y b.y:
	echo $@
ifeq ($(MODE),one)
KIND = kind of one
ALL = $(TOOL) one
else ifneq ($(MODE:x=y), two)
KIND = kind of another
else
own: EXTRA_FLAG = --two
endif
ifdef EXTRA
KIND += and extra
PLACE = extra
chosen: needed
	echo $@ in a condition
else
PLACE = plain
endif
sides: own
	echo $@ $(KIND) $(ALL) $(PLACE)
ifeq "$(MODE)" "one"
	echo $@ again one $(KIND)
ifndef EXTRA
	echo $@ one and plain $(EXTRA_FLAG)
endif
endif
chosen:
ifeq ($(MODE),two)
	echo $@ for two $(EXTRA_FLAG)
endif
last:
include mk/more.mk
"""


# In a value every space counts, and so does each backslash in front of a "#".
SPACE_AND_COMMENTS = r"""
EMPTY =
WHICH = $(NAME)
NAME = part # a comment
SPACE := $(EMPTY) $(EMPTY)
HASH = a\#b\\# a comment
MORE	 =	 x  \
  \
	y\\\
z	
MORE += $(EMPTY)
MORE +=
LATER =
LATER += first
define TEXT
  one $(1) # stays \
    joined
define INNER
endef
	endef
endef # a comment
define TEXT_AGAIN
$(TEXT)
endef
export SHOWN = [$(SPACE)] # a comment ; no recipe
t: OWN = x ; y # a comment
t: NAME +=
NAMED = <$(0) $(1)|$2$3>
CALLS = $(call NAMED,$(call NAMED,$(1),x),(a,(b))) $(call NAMED) $(call NAMED ,$(NAMED),,3)
t: EMPTY += joined
t: ONE = part
t: ONE +=
t: ONE_NOW := part
t: ONE_NOW += $(LATER_EMPTY)
t: TWO +=
t: TWO += second
t : $(if ,:;#) d \
 d ; echo inline [$(NAME)] # for the shell
	echo [$(NAME)_x] [$(SPACE)] [$(HASH)] [$(MORE)] [$(LATER)] [$(SHOWN)] [$(OWN)]
	echo $(ONE)_x $(ONE_NOW)_x [$(TWO)] $(call CALLS,1) $(1)$(0)
	echo $(call TEXT_AGAIN,a \
	   b) \
	   c # for the shell
d:
	echo $(NAME)_x
ifeq ($(NAME),part)
	echo only when given
endif
ifeq ( part  , part )
	echo never
endif
ifeq ($(EMPTY)part  ,  $(EMPTY)part)
	echo once
endif
ifeq "$(NAME)" "part "
	echo with its space
endif
ifdef $(EMPTY)EMPTY
	echo only when given
endif
ifdef $(WHICH)
	echo only when given
endif
part = set
FOUND := $(shell echo)
LATER_FOUND = $(shell echo)
e:
ifdef FOUND
	echo only when given
else
	echo nothing is found
endif
ifdef LATER_FOUND
	echo found
endif
ifdef $(WHICH)
	echo set
endif
"""


def _run_make(vault: Path, *arguments: str) -> str:
    if MAKE is None:
        pytest.skip("make is not installed")
    return subprocess.run(
        [MAKE, "-rR", *arguments],
        cwd=vault,
        env={"PATH": os.environ["PATH"], "LC_ALL": "C"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    ).stdout


def _lines(text: str) -> list[str]:
    """Split at line feeds, but not at one behind a backslash."""
    return re.findall(r"(?:[^\\\n]|\\.)+", text, re.DOTALL)


def _commands_of_make(vault: Path, targets: set[str], choices: dict[str, list[str | None]]) -> set[str]:
    """Return what Make would run for each target, with each choice of the variables, None for not given."""
    commands: set[str] = set()
    for target, *values in product(sorted(targets), *choices.values()):
        chosen = [f"{name}={value}" for name, value in zip(choices, values, strict=True) if value is not None]
        # Make runs a line with $(MAKE) even with -n, so nothing is left to run it.
        shown = _run_make(vault, "-n", "SHELL=/bin/true", "PYTHON=python", *chosen, target)
        commands.update(" ".join(line.split()) for line in _lines(shown) if not line.startswith("make: "))
    return commands


def _commands_read_here(vault: Path) -> set[str]:
    return {
        " ".join(command.replace("${PYTHON}", "python").split())
        for _target, command in makefile_commands(vault)
    }


def test_the_commands_are_those_that_make_runs(tmp_path: Path) -> None:
    (tmp_path / "mk").mkdir()
    (tmp_path / "mk" / "more.mk").write_text("more: own\n\techo $@ $(TOOL)\n", encoding="utf-8-sig")
    # Python's splitlines() ends a line at each of these characters. Make does not.
    separated = "separated:\n# note\u2028other: x\n\techo $@ a\x0bb\x0cc\x85d\u2028e\n"
    # A byte order mark in front is no part of the first name.
    (tmp_path / "Makefile").write_text(EVERY_KIND_OF_LINE.lstrip() + separated, encoding="utf-8-sig")
    targets = set(MakefileReader(tmp_path).rules)

    expected = _commands_of_make(tmp_path, targets, {"MODE": [None, "one", "two", "three"], "EXTRA": [None, "", "yes"]})

    assert len(expected) > 40
    assert _commands_read_here(tmp_path) == expected


def test_space_and_comments_are_those_of_make(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_bytes(SPACE_AND_COMMENTS.replace("endif\n", "endif\r\n").encode())

    made = {
        command
        for name, empty, target in product([[], ["NAME=$${NAME}"]], [[], ["EMPTY=$${EMPTY}"]], "tde")
        for command in _lines(_run_make(tmp_path, "-n", *name, *empty, target))
        if not command.startswith("make: ")
    }

    assert len(made) > 13
    # Only a given value, "NAME=part" for example, makes the other side of these conditions hold.
    assert {command for _target, command in makefile_commands(tmp_path)} == made | {"echo only when given"}


def test_a_tested_variable_is_the_one_of_the_makefile_or_a_given_one(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "MODE ?= slow\n"
        "LEVEL = $(MODE)\n"
        "ifeq ($(MODE),fast)\nfirst:\n\techo $@ $(MODE) $(LEVEL)\nelse\nfirst:\n\techo $@ not $(MODE)\nendif\n"
        "ifeq ($(EXTRA),)\nEXTRA = $(LEVEL)\nendif\n"
        "ifeq (slow,$(filter-out x,$(EXTRA)))\nendif\n"
        "ifeq ($(EXTRA),slow)\nKIND = as slow as $(MODE)\ninclude more.mk\nelse\nKIND = $(EXTRA)\nendif\n"
        "ifeq ($(MODE),fast)\nPART := now\nendif\nPART += $(LATER)\nLATER = later\nKIND += $(PART)\n"
        "ifndef NEVER\nMODE = changed\nendif\n"
        "second: MODE = own\n"
        "ifeq ($(MODE),changed)\nKIND += changed\nendif\n"
        "ifdef MODE\nKIND += set\nendif\n"
        "second:\n\techo $@ $(KIND) $(MODE)\n",
        encoding="utf-8",
    )
    (tmp_path / "more.mk").write_text("KIND += included\n", encoding="utf-8")
    # The reader cannot know a given value that decides nothing. It has the word "${MODE}" there,
    # which stands for any value, and Make is given that word too.
    choices: dict[str, list[str | None]] = {
        "MODE": [None, "", "fast", "slow", "changed", "other", "$${MODE}"],
        "LEVEL": [None, "", "slow", "$${LEVEL}"],
        "EXTRA": [None, "", "slow", "$${EXTRA}"],
        "NEVER": [None, "x"],
    }

    made = _commands_of_make(tmp_path, {"first", "second"}, choices)
    read = _commands_read_here(tmp_path)

    assert read - made == set()
    patterns = [re.sub(r"\\ \\\$\\\{\w+\\\}", "(?: .+)?", re.escape(command)) for command in read]
    assert {command for command in made if not any(re.fullmatch(pattern, command) for pattern in patterns)} == set()
    assert {"echo first fast fast", "echo first not slow", "echo second as slow as own included later changed set own"} <= read


def test_all_that_make_reads_from_the_makefile_of_this_repository_is_read() -> None:
    variables, _, rules = _run_make(REPO_ROOT, "-pq", "no-such-target").partition("\n# Implicit Rules\n")
    recipes: set[tuple[str, str]] = set()
    target = ""
    for line in _lines(rules):
        if line.startswith("\t"):
            recipes.add((target, line.replace("\\\n\t", "\\\n").strip()))
        elif not line.startswith("#"):
            target = re.split(r"::?(?: |$)", line, maxsplit=1)[0]
    values = re.findall(r"^# makefile \(from .*\)\n(\S+) = (.*)$", variables, re.MULTILINE)
    reader = MakefileReader(REPO_ROOT)

    assert len(recipes) > 100
    assert len(values) > 100
    recipes_here = {
        (target, line.strip()) for target, read in reader.rules.items() for rule in read for line, _sides in rule.recipe
    }
    assert recipes - recipes_here == set()
    values_here = {(name, setting.value.strip()) for name, read in reader.settings.items() for setting in read}
    assert {(name, value.strip()) for name, value in values} - values_here == set()


def test_a_variable_of_one_target_stays_with_what_it_needs(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "TOOL = ops.scripts.run\n"
        "docs: TOOL = ops.scripts.shown\n"
        "docs:\n\techo $(PYTHON) -m $(TOOL)\n"
        "all: TOOL = ops.scripts.needed\n"
        "all: show\n"
        "show:\n\t$(PYTHON) -m $(TOOL)\n",
        encoding="utf-8",
    )

    assert makefile_script_module_targets(tmp_path) == {"ops.scripts.needed": ["show"], "ops.scripts.run": ["show"]}


def test_every_choice_of_independent_conditions_is_followed(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "ifeq ($(A),1)\nLEFT = one\nelse\nLEFT = two\nendif\n"
        "ifeq ($(B),1)\nRIGHT = one\nelse\nRIGHT = two\nendif\n"
        "ifeq ($(A),1)\nAGAIN = one\nelse ifeq ($(A),2)\nAGAIN = two\nendif\n"
        "report:\n\t$(PYTHON) -m ops.scripts.$(LEFT)_$(RIGHT)_$(AGAIN)\n",
        encoding="utf-8",
    )

    assert set(makefile_script_module_targets(tmp_path)) == {
        f"ops.scripts.{choice}"
        for choice in ("one_one_one", "one_two_one", "two_one_two", "two_two_two", "two_one_", "two_two_")
    }


def test_the_text_inside_a_make_function_is_not_for_the_shell(tmp_path: Path) -> None:
    (tmp_path / "Makefile").write_text(
        "report: x\n"
        "\t$(info shown; $(PYTHON) -m ops.scripts.shown)$(PYTHON) -m ops.scripts.run $(if $(X),--x,)\n"
        "\techo $$($(PYTHON) -m ops.scripts.substituted; $(MAKE) $(strip a (b) c)) $$HOME $$@ $@ $<\n",
        encoding="utf-8",
    )

    assert makefile_commands(tmp_path) == [
        ("report", "${info}${PYTHON} -m ops.scripts.run ${if}"),
        ("report", "echo $(${PYTHON} -m ops.scripts.substituted; ${MAKE} ${strip}) $HOME $@ report ${automatic}"),
    ]


@pytest.mark.parametrize(
    "line",
    [
        "$(eval TOOL = x)",
        "private TOOL = x",
        "report: private TOOL = x",
        "override TOOL = x",
        "%.o: TOOL = x",
        "undefine TOOL",
        "SHELL = python3",
        "report: SHELL = python3",
        ".RECIPEPREFIX = >",
        ".ONESHELL:",
    ],
)
def test_a_line_that_is_not_understood_is_no_guess(tmp_path: Path, line: str) -> None:
    (tmp_path / "Makefile").write_text(f"{line}\nreport:\n\techo\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Makefile: this check does not know how to read this line"):
        makefile_commands(tmp_path)
