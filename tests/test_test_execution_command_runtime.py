from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from ops.scripts.core.command_runtime import TimedProcessResult
from ops.scripts.test.test_execution_command_runtime import (
    build_execution_environment,
    classify_interpreter_path,
    classify_status,
    collection_semantic_command,
    parse_pytest_counts,
    pytest_launcher,
    semantic_command,
)


class TestExecutionCommandRuntimeTests(unittest.TestCase):
    def test_semantic_command_ignores_executable_path_before_pytest_module(self) -> None:
        self.assertEqual(
            semantic_command(["/tmp/venv/bin/python", "-m", "pytest", "-q", "tests"]),
            ["-m", "pytest", "-q", "tests"],
        )

    def test_launcher_keeps_interpreter_option_values_and_stops_at_script_entrypoints(self) -> None:
        options = ["-OW", "ignore", "-X", "pytest", "--check-hash-based-pycs", "always"]
        command = ["python", *options, "-m", "pytest", "-q"]
        self.assertEqual(pytest_launcher(command), command[:-1])
        self.assertEqual(semantic_command(command), command[1:])
        self.assertEqual(pytest_launcher(["python", "script.py", "-m", "pytest"]), [])
        self.assertEqual(pytest_launcher(["python", "-m", "other", "-m", "pytest"]), [])

    def test_collection_semantic_command_ignores_only_junit_output_path(self) -> None:
        self.assertEqual(
            collection_semantic_command(
                [
                    "python3",
                    "-m",
                    "pytest",
                    "--junit-xml",
                    "build/full.junit.xml",
                    "-m",
                    "report_contract_core",
                    "-p",
                    "no:cacheprovider",
                ]
            ),
            [
                "-m",
                "pytest",
                "-m",
                "report_contract_core",
                "-p",
                "no:cacheprovider",
            ],
        )
        self.assertEqual(
            collection_semantic_command(
                ["pytest", "--junitxml=build/full.junit.xml", "tests"]
            ),
            ["pytest", "tests"],
        )
        self.assertEqual(
            semantic_command([".venv/bin/pytest", "-q", "tests"]),
            [".venv/bin/pytest", "-q", "tests"],
        )

    def test_interpreter_path_classifies_repo_and_external_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            self.assertEqual(classify_interpreter_path(vault, "python"), "path_lookup")
            self.assertEqual(classify_interpreter_path(vault, ".venv/bin/python"), "repo_virtualenv")
            self.assertEqual(
                classify_interpreter_path(vault, (vault / "tools" / "python").as_posix()),
                "repo_absolute",
            )

    def test_parsed_pythonpath_is_portable_across_checkouts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            digests = []
            for name in ("original", "copy"):
                vault = Path(temp) / name
                vault.mkdir()
                (vault / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
                env = build_execution_environment(vault, [sys.executable, "-m", "pytest"])
                digests.append(env["pytest_options_sha256"])
            self.assertIsNotNone(digests[0])
            self.assertEqual(*digests)

    def test_parse_counts_and_status_share_pytest_outcome_semantics(self) -> None:
        counts = parse_pytest_counts("3 passed, 1 failed, 1 subtest passed, 5 subtests passed, 2 warnings")

        self.assertEqual(counts["passed"], 3)
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(counts["subtests_passed"], 5)
        self.assertEqual(counts["warnings"], 2)
        self.assertEqual(
            classify_status(
                TimedProcessResult(
                    args=["python", "-m", "pytest"],
                    returncode=1,
                    stdout="",
                    stderr="",
                    timed_out=False,
                    timeout_seconds=60,
                    termination_reason="exited",
                ),
                counts,
            ),
            "partial-pass",
        )


if __name__ == "__main__":
    unittest.main()
