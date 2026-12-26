from __future__ import annotations

import datetime as dt
import json
import re
import tempfile
import unittest
from pathlib import Path

import pytest

from ops.scripts.core.anti_slop_admission_runtime import (
    validate_operator_inventory_admission,
    validate_script_lifecycle_admission,
    validate_script_reachability,
)
from ops.scripts.core.gate_effect_vocabulary import GATE_EFFECTS
from ops.scripts.core.make_target_inventory import build_report
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_runtime import load_schema
from ops.scripts.core.script_reachability_runtime import scan_script_references
from tests.minimal_vault_runtime import REPO_ROOT, seed_minimal_vault

pytestmark = [pytest.mark.public, pytest.mark.report_contract]

GATE_EFFECT_VOCABULARY_SCHEMA = REPO_ROOT / "ops/schemas/gate-effect-vocabulary.schema.json"
OPERATOR_INVENTORY_SCHEMA = REPO_ROOT / "ops/schemas/make-target-inventory-operator.schema.json"
SCRIPT_LIFECYCLE_SCHEMA = REPO_ROOT / "ops/schemas/script-lifecycle-policy.schema.json"
OPERATOR_INVENTORY = REPO_ROOT / "ops/make-target-inventory-operator.json"
SCRIPT_LIFECYCLE_POLICY = REPO_ROOT / "ops/script-lifecycle-policy.json"
INLINE_GATE_EFFECT_ENUM_RE = re.compile(
    r'"gate_effect"\s*:\s*\{[^}]*"enum"\s*:',
    re.MULTILINE,
)


def fixed_context(*, day: str = "2026-06-20") -> RuntimeContext:
    moment = dt.datetime.fromisoformat(f"{day}T12:00:00+00:00")
    return RuntimeContext(display_timezone=dt.UTC, clock=lambda: moment)


class AntiSlopAdmissionRuntimeTests(unittest.TestCase):
    def test_repo_operator_and_lifecycle_inventory_pass_admission(self) -> None:
        report = build_report(REPO_ROOT, context=fixed_context())

        self.assertEqual(report["anti_slop_admission"]["status"], "pass")
        self.assertEqual(report["anti_slop_admission"]["cli_surface_inventory"]["status"], "pass")
        self.assertEqual(
            report["anti_slop_admission"]["cli_surface_inventory"]["unclassified_module_count"],
            0,
        )
        self.assertEqual(
            report["anti_slop_admission"]["cli_surface_inventory"]["unresolved_module_count"],
            0,
        )
        self.assertEqual(report["summary"]["anti_slop_violation_count"], 0)
        self.assertIn("make-target-inventory", report["phony_targets"])
        self.assertIn("sync-derived", report["phony_targets"])
        self.assertIn("sync-derived-check", report["phony_targets"])

    def test_expired_remove_after_fails_operator_inventory(self) -> None:
        payload = {
            "operator_entrypoints": [
                {
                    "target": "alpha",
                    "category": "setup",
                    "purpose": "Test operator entrypoint.",
                    "replacement": "make alpha",
                    "deprecated_at": "2026-01-01",
                    "remove_after": "2026-01-02",
                }
            ]
        }

        violations = validate_operator_inventory_admission(
            payload,
            makefile_targets={"alpha"},
            today=dt.date(2026, 6, 20),
        )

        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]["field"], "remove_after")

    def test_missing_purpose_or_replacement_fail_operator_inventory(self) -> None:
        payload = {
            "operator_entrypoints": [
                {
                    "target": "alpha",
                    "category": "setup",
                    "purpose": "",
                    "replacement": "",
                    "deprecated_at": None,
                    "remove_after": None,
                }
            ]
        }

        violations = validate_operator_inventory_admission(
            payload,
            makefile_targets={"alpha"},
            today=dt.date(2026, 6, 20),
        )

        self.assertEqual({item["field"] for item in violations}, {"purpose", "replacement"})

    def test_removal_ready_requires_remove_after_in_lifecycle_admission(self) -> None:
        payload = {
            "modules": [
                {
                    "canonical_module": "ops.scripts.core.sample",
                    "rationale": "Sample module.",
                    "replacement": "make sample",
                    "lifecycle": "helper",
                    "removal_ready": True,
                }
            ]
        }

        violations = validate_script_lifecycle_admission(payload, today=dt.date(2026, 6, 20))

        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]["field"], "remove_after")

    def test_public_cli_lifecycle_module_allows_empty_replacement(self) -> None:
        payload = {
            "modules": [
                {
                    "canonical_module": "ops.scripts.mechanism.finalize_run",
                    "rationale": "Installed public CLI.",
                    "replacement": "",
                    "lifecycle": "public_cli",
                    "removal_ready": False,
                }
            ]
        }

        violations = validate_script_lifecycle_admission(payload, today=dt.date(2026, 6, 20))

        self.assertEqual(violations, [])

    def test_lifecycle_admission_derives_module_path_from_canonical_module(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            module_path = vault / "ops" / "scripts" / "core" / "sample.py"
            module_path.parent.mkdir(parents=True)
            module_path.write_text("def main(): pass\n", encoding="utf-8")
            payload = {
                "modules": [
                    {
                        "canonical_module": "ops.scripts.core.sample",
                        "rationale": "Sample module.",
                        "replacement": "make sample",
                        "lifecycle": "helper",
                        "removal_ready": False,
                    }
                ]
            }

            violations = validate_script_lifecycle_admission(
                payload,
                today=dt.date(2026, 6, 20),
                vault=vault,
            )

        self.assertEqual(violations, [])

    def test_lifecycle_admission_rejects_legacy_path_that_does_not_match_module(self) -> None:
        payload = {
            "modules": [
                {
                    "canonical_module": "ops.scripts.core.sample",
                    "path": "ops/scripts/release/sample.py",
                    "rationale": "Sample module.",
                    "replacement": "make sample",
                    "lifecycle": "helper",
                    "removal_ready": False,
                }
            ]
        }

        violations = validate_script_lifecycle_admission(
            payload,
            today=dt.date(2026, 6, 20),
        )

        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]["field"], "path")

    def _write_script_tree(self, vault: Path, files: dict[str, str]) -> None:
        for relative_path, text in files.items():
            path = vault / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def test_reachability_follows_every_kind_of_entry_point_and_use(self) -> None:
        flat_names = ("made", "aliased", "alias_member")
        files = {
            "ops/script-flat-import-aliases.json": json.dumps(
                {"aliases": [{"canonical_module": f"ops.scripts.core.{name}"} for name in flat_names]}
            ),
            "Makefile": (
                "run:\n"
                "\t$(PYTHON) -m ops.scripts.made\n"
                "\t@$(PYTHON) -m ops.scripts.core.made || echo '$(PYTHON) -m ops.scripts.core.printed_by_make'\n"
                "\t$(PYTHON) -m ops.scripts.unregistered\n"
                "\t@echo $(SHOWN) # $(PYTHON) -m ops.scripts.core.commented_out\n"
                "\t$(RUN) -m ops.scripts.core.shown_by_variable\n"
                "\t$(COMMAND) --check -- $(PYTHON) -m ops.scripts.core.argument_in_make\n"
                "\t$(PYTHON) -c 'from ops.scripts.core import inline_in_make'\n"
                "\t$(PYTHON) ops/scripts/core/file_part.py; $(PYTHON) ops/scripts/aliased.py\n"
                "again: run # once; $(PYTHON) -m ops.scripts.core.commented_out\n"
                "SHOWN = $(PYTHON) -m ops.scripts.core.shown_in_make\n"
                "RUN = echo $(PYTHON)\n"
                "COMMAND = $(PYTHON) -m ops.scripts.core.variable_part # $(PYTHON) -m ops.scripts.core.commented_out\n"
            ),
            "pyproject.toml": '[project.scripts]\nwiki = "ops.scripts.core.console:main"\n',
            ".github/workflows/ci.yml": (
                "name: python -m ops.scripts.core.workflow_name\n"
                "jobs:\n"
                "  check:\n"
                "    name: python -m ops.scripts.core.job_name\n"
                "    steps:\n"
                "    - uses: ./.github/actions/setup\n"
                "      # python -m ops.scripts.core.commented_out\n"
                "    - name: python -m ops.scripts.core.step_name\n"
                "      env:\n"
                "        HINT: python -m ops.scripts.core.step_env\n"
                "      run: python -m ops.scripts.core.workflow_step --out x\n"
                "    - run: |\n"
                "        # python -m ops.scripts.core.commented_out\n"
                '        echo "python -m ops.scripts.core.printed_by_step"\n'
                "        python - <<'PY'\n"
                "        from ops.scripts.core import (\n"
                "            inline_part,\n"
                "        )\n"
                "        PY\n"
                "        python -c 'import ops.scripts.core.argument_part'\n"
                "        cat <<'PY'\n"
                "        from ops.scripts.core import shown_by_step\n"
                "        PY\n"
                "    - shell: python\n"
                "      run: import ops.scripts.core.python_step, never_run\n"
                "    - run: ${{ matrix.python }} -m ops.scripts.core.matrix_step\n"
                "    - run: python run_report.py && python -m checks.report && python .github/scripts/step.py\n"
                "    - run: python tests/run_x.py; python -P -m never_run; cd docs && python -m never_run\n"
                "    - {working-directory: docs, run: python build.py}\n"
                "  reused:\n"
                "    uses: ./.github/workflows/other.yml\n"
            ),
            # A file outside ops/scripts leads on to what it imports, unless it is a test.
            "run_report.py": "import json, run_part\nfrom ops.scripts.core import root_file\n",
            "run_part.py": "import run_report, tests.test_x\nimport ops.scripts.core.root_part\n",
            "checks/__init__.py": "import ops.scripts.core.local_package\n",
            "checks/__main__.py": "from ops.scripts.core import not_run\n",
            # "helpers" is the file beside a script, but the one in the working directory for "-m".
            "checks/report.py": "from . import part\nimport helpers\n",
            "helpers.py": "import ops.scripts.core.root_helper\n",
            "checks/helpers.py": "import ops.scripts.core.not_run\n",
            ".github/scripts/helpers.py": "import ops.scripts.core.script_helper\n",
            "checks/part.py": "from ops.scripts.core import local_part\n",
            ".github/scripts/step.py": "import step_part, helpers\n",
            ".github/scripts/step_part.py": "import ops.scripts.core.beside_part\n",
            "docs/build.py": "import ops.scripts.core.other_folder\n",
            "never_run.py": "from ops.scripts.core import not_run\n",
            "tests/run_x.py": "from ops.scripts.core import only_tested\n",
            # A step runs in the shell of its own, its job or its workflow, whichever is nearest.
            ".github/workflows/shells.yml": (
                "defaults:\n  run:\n    shell: python\n"
                "jobs:\n"
                "  workflow:\n"
                "    runs-on: windows-latest\n"
                "    steps:\n"
                "    - run: import ops.scripts.core.workflow_shell\n"
                "    - run: python -m ops.scripts.core.text_for_python\n"
                "    - {shell: bash, run: python -m ops.scripts.core.step_shell}\n"
                "    - {shell: pwsh, run: python -m ops.scripts.core.text_for_powershell}\n"
                "  job:\n"
                "    defaults:\n      run:\n        shell: bash\n        working-directory: ops/scripts\n"
                "    steps:\n"
                "    - run: python -m ops.scripts.core.job_shell; python core/job_directory.py\n"
                "    - {working-directory: tools, run: python core/other_directory.py}\n"
            ),
            # The shell of each runner in a matrix is known when the matrix is written out.
            ".github/workflows/matrix.yml": (
                "jobs:\n"
                "  listed:\n"
                "    runs-on: ${{ matrix.os }}\n"
                "    strategy:\n      matrix:\n"
                "        os: [windows-latest, ubuntu-latest]\n        tier: [fast, public]\n"
                "        exclude: [{os: ubuntu-latest, tier: fast}]\n"
                "    steps:\n    - run: python -m ops.scripts.core.matrix_list\n"
                "  included:\n"
                "    runs-on: ${{ matrix.system }}-${{ matrix.version }}\n"
                "    strategy: {matrix: {include: [{system: windows, version: 11}, {system: macos, version: 15}]}}\n"
                "    steps:\n    - run: python -m ops.scripts.core.matrix_include\n"
                "  windows:\n"
                "    runs-on: ${{ matrix.os }}\n"
                "    strategy:\n      matrix:\n"
                "        os: [windows-latest, ubuntu-latest]\n        tier: [fast, public]\n"
                "        exclude: [{os: ubuntu-latest, tier: fast}, {os: ubuntu-latest, tier: public}]\n"
                "    steps:\n    - run: python -m ops.scripts.core.text_for_windows\n"
                "  replaced:\n"
                "    runs-on: ${{ matrix.os }}\n"
                "    strategy: {matrix: {tier: [fast], include: [{os: ubuntu-latest}, {os: windows-latest}]}}\n"
                "    steps:\n    - run: python -m ops.scripts.core.text_for_windows\n"
                "  computed:\n"
                "    runs-on: ${{ matrix.os }}\n"
                "    strategy: {matrix: {os: '${{ fromJSON(needs.plan.outputs.os) }}', exclude: '${{ inputs.x }}'}}\n"
                "    steps:\n    - run: python -m ops.scripts.core.text_for_windows\n"
            ),
            ".github/workflows/windows.yml": (
                "jobs:\n  windows:\n    runs-on: windows-latest\n"
                "    steps:\n    - run: python -m ops.scripts.core.text_for_windows\n"
            ),
            ".github/actions/setup/action.yml": (
                "runs:\n  using: composite\n  steps:\n  - run: python -m ops.scripts.core.action_step\n"
            ),
            # GitHub runs neither of these.
            ".github/actions/setup/example.yml": (
                "runs:\n  using: composite\n  steps:\n  - run: python -m ops.scripts.core.example_step\n"
            ),
            ".github/workflows/examples/ci.yml": (
                "jobs:\n  x:\n    steps:\n    - run: python -m ops.scripts.core.example_step\n"
            ),
            "tools/check.py": (
                "\ufefffrom ops.scripts.core import tool_part\nfrom ops.scripts.alias_member import value\n"
            ),
            "tools/nested/__init__.py": "",
            "tools/nested/check.py": "from ops.scripts.core import nested_tool_part\n",
            "tests/test_x.py": "from ops.scripts.core import only_tested\n",
            "ops/scripts/__init__.py": "",
            "ops/scripts/core/__init__.py": "from . import package_part\n",
            "ops/scripts/core/made.py": (
                "import shared.part\n"
                "def main():\n"
                "    from .lazy import value\n"
                '    print([PYTHON, "-m", "ops.scripts.core.only_named"])\n'
                '    run([PYTHON, "-m", "ops.scripts.core.started_by_name"])\n'
            ),
            # A console script is started from another folder.
            "ops/scripts/core/console.py": "import ops.scripts.release.absolute, never_run\n",
            "shared/part.py": "import ops.scripts.core.through_shared\n",
            "ops/scripts/release/absolute.py": "",
        }
        used = (
            "workflow_step", "action_step", "inline_part", "tool_part", "nested_tool_part",
            "package_part", "lazy", "variable_part", "inline_in_make",
            "argument_part", "python_step", "matrix_step", "file_part",
            "workflow_shell", "step_shell", "job_shell", "job_directory",
            "root_file", "root_part", "local_package", "local_part", "beside_part", "other_folder",
            "through_shared", "root_helper", "script_helper", "alias_member",
            "matrix_list", "matrix_include",
        )
        # The text names these modules, but nothing runs or can import them. For
        # "started_by_name" that cannot be told from the text, so it needs a reason.
        unused = {
            "commented_out", "only_tested", "only_named", "workflow_name", "job_name", "step_name",
            "step_env", "printed_by_step", "printed_by_make", "unregistered", "shown_in_make",
            "shown_by_variable", "shown_by_step", "argument_in_make", "started_by_name", "aliased",
            "text_for_python", "text_for_powershell", "text_for_windows", "other_directory",
            "not_run", "example_step",
        }
        for name in (*used, *unused):
            files[f"ops/scripts/core/{name}.py"] = ""
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            self._write_script_tree(vault, files)

            unreached = scan_script_references(vault).unreached()

        self.assertEqual(unreached, {f"ops.scripts.core.{name}" for name in unused})

    def test_an_unreached_module_needs_a_reason_and_a_reached_one_must_not_have_one(self) -> None:
        def violations_with(*kept: str) -> list[str]:
            with tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                overrides = {
                    "$schema": "ops/schemas/script-lifecycle-overrides.schema.json",
                    "version": 1,
                    "description": "test",
                    "overrides": [],
                    "kept_without_entry_point": [
                        {"canonical_module": f"ops.scripts.core.{name}", "reason": "Run by hand."}
                        for name in kept
                    ],
                }
                self._write_script_tree(
                    vault,
                    {
                        "Makefile": "run:\n\t$(PYTHON) -m ops.scripts.core.made\n",
                        "ops/scripts/core/made.py": "",
                        "ops/scripts/core/by_hand.py": "from .by_hand_part import x\n",
                        "ops/scripts/core/by_hand_part.py": "",
                        "ops/script-lifecycle-overrides.json": json.dumps(overrides),
                    },
                )
                return [
                    f"{item['surface'].rpartition('.')[2]}: {item['message'].split(';')[0]}"
                    for item in validate_script_reachability(vault)
                ]

        unused = "no Make target, console script, workflow step, tool or other module uses this module"
        self.assertEqual(violations_with(), [f"by_hand: {unused}", f"by_hand_part: {unused}"])
        self.assertEqual(violations_with("by_hand"), [])
        self.assertEqual(
            violations_with("by_hand", "made", "removed"),
            ["made: an entry point reaches this module", "removed: this module does not exist"],
        )

    def test_make_inventory_derives_script_lifecycle_when_stored_policy_is_absent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(
                vault,
                schema_names=[
                    "make-target-inventory.schema.json",
                    "make-target-inventory-operator.schema.json",
                    "script-lifecycle-policy.schema.json",
                ],
            )
            script_path = vault / "ops" / "scripts" / "core" / "derived_lifecycle.py"
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("def main(): pass\n", encoding="utf-8")
            (vault / "Makefile").write_text(
                ".PHONY: derived-lifecycle\n"
                "derived-lifecycle:\n"
                "\t$(PYTHON) -m ops.scripts.core.derived_lifecycle\n",
                encoding="utf-8",
            )
            (vault / "ops" / "script-output-surfaces.json").write_text(
                '{"surfaces":[]}\n',
                encoding="utf-8",
            )

            report = build_report(vault, context=fixed_context())

        self.assertEqual(report["anti_slop_admission"]["status"], "pass")
        self.assertFalse(report["anti_slop_admission"]["script_lifecycle"]["present"])
        self.assertEqual(
            report["anti_slop_admission"]["cli_surface_inventory"][
                "unclassified_module_count"
            ],
            0,
        )

    def test_make_inventory_fails_when_script_surface_is_missing_lifecycle_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(
                vault,
                schema_names=[
                    "make-target-inventory.schema.json",
                    "make-target-inventory-operator.schema.json",
                    "script-lifecycle-policy.schema.json",
                ],
            )
            (vault / "ops" / "schemas" / "script-lifecycle-policy.schema.json").write_text(
                SCRIPT_LIFECYCLE_SCHEMA.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            script_path = vault / "ops" / "scripts" / "core" / "missing_lifecycle.py"
            script_path.parent.mkdir(parents=True, exist_ok=True)
            script_path.write_text("def main(): pass\n", encoding="utf-8")
            (vault / "Makefile").write_text(
                ".PHONY: missing-lifecycle\n"
                "missing-lifecycle:\n"
                "\t$(PYTHON) -m ops.scripts.core.missing_lifecycle\n",
                encoding="utf-8",
            )
            (vault / "ops" / "script-output-surfaces.json").write_text(
                '{"surfaces":[]}\n',
                encoding="utf-8",
            )
            (vault / "ops" / "script-lifecycle-policy.json").write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/script-lifecycle-policy.schema.json",
                        "version": 1,
                        "description": "test",
                        "lifecycle_values": [
                            "public_cli",
                            "make_only",
                            "report_generator",
                            "helper",
                            "test_only",
                            "legacy_delete",
                        ],
                        "install_state_values": [
                            "public_cli",
                            "transitional_installed",
                            "not_installed",
                        ],
                        "modules": [],
                    }
                ),
                encoding="utf-8",
            )

            report = build_report(vault, context=fixed_context())

        self.assertEqual(report["status"], "fail")
        self.assertEqual(report["anti_slop_admission"]["status"], "fail")
        self.assertEqual(
            report["anti_slop_admission"]["cli_surface_inventory"]["unclassified_module_count"],
            1,
        )
        self.assertEqual(
            report["anti_slop_admission"]["violations"],
            [
                {
                    "surface": (
                        "ops/script-lifecycle-policy.json#"
                        "ops.scripts.core.missing_lifecycle"
                    ),
                    "field": "canonical_module",
                    "message": (
                        "runnable script surface is missing lifecycle policy classification"
                    ),
                }
            ],
        )

    def test_gate_effect_vocabulary_schema_matches_python_constants(self) -> None:
        schema = json.loads(GATE_EFFECT_VOCABULARY_SCHEMA.read_text(encoding="utf-8"))
        enum_values = schema["$defs"]["gate_effect"]["enum"]

        self.assertEqual(tuple(enum_values), GATE_EFFECTS)

    def test_operator_inventory_schema_references_gate_effect_vocabulary(self) -> None:
        text = OPERATOR_INVENTORY_SCHEMA.read_text(encoding="utf-8")

        self.assertIn(
            '"$ref": "https://llmwiki/schemas/gate-effect-vocabulary#/$defs/gate_effect"',
            text,
        )
        self.assertIsNone(INLINE_GATE_EFFECT_ENUM_RE.search(text))

    def test_script_lifecycle_schema_has_no_inline_gate_effect_enum(self) -> None:
        text = SCRIPT_LIFECYCLE_SCHEMA.read_text(encoding="utf-8")

        self.assertNotIn("gate_effect", text)

    def test_repo_operator_inventory_validates_against_schema(self) -> None:
        from ops.scripts.core.schema_runtime import validate_with_schema

        payload = json.loads(OPERATOR_INVENTORY.read_text(encoding="utf-8"))
        self.assertEqual(
            validate_with_schema(payload, load_schema(OPERATOR_INVENTORY_SCHEMA)),
            [],
        )

    def test_repo_script_lifecycle_validates_against_updated_schema(self) -> None:
        from ops.scripts.core.schema_runtime import validate_with_schema

        payload = json.loads(SCRIPT_LIFECYCLE_POLICY.read_text(encoding="utf-8"))
        self.assertEqual(validate_with_schema(payload, load_schema(SCRIPT_LIFECYCLE_SCHEMA)), [])

    def test_make_target_inventory_fails_when_operator_target_missing_from_makefile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            (vault / "Makefile").write_text(
                ".PHONY: alpha\nalpha:\n\t@echo alpha\n",
                encoding="utf-8",
            )
            operator_dir = vault / "ops"
            operator_dir.mkdir()
            (operator_dir / "make-target-inventory-operator.json").write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/make-target-inventory-operator.schema.json",
                        "description": "test",
                        "operator_entrypoints": [
                            {
                                "target": "missing-target",
                                "category": "setup",
                                "purpose": "Missing from makefile.",
                                "replacement": "make missing-target",
                                "deprecated_at": None,
                                "remove_after": None,
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (operator_dir / "script-lifecycle-policy.json").write_text(
                json.dumps(
                    {
                        "$schema": "ops/schemas/script-lifecycle-policy.schema.json",
                        "version": 1,
                        "description": "test",
                        "lifecycle_values": ["helper"],
                        "install_state_values": ["not_installed"],
                        "modules": [],
                    }
                ),
                encoding="utf-8",
            )

            report = validate_operator_inventory_admission(
                json.loads(
                    (vault / "ops" / "make-target-inventory-operator.json").read_text(
                        encoding="utf-8"
                    )
                ),
                makefile_targets={"alpha"},
                today=dt.date(2026, 6, 20),
            )

            self.assertEqual(len(report), 1)
            self.assertEqual(report[0]["field"], "target")


if __name__ == "__main__":
    unittest.main()
