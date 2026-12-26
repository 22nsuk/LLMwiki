from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

import pytest

from ops.scripts.mechanism.system_log_split import migrate_system_log
from ops.scripts.public.review_surface_manifest import (
    DEFAULT_JSON_OUT,
    DEFAULT_MD_OUT,
    ReviewSurfaceOutputContractError,
    build_manifest,
    main as review_surface_manifest_main,
    render_markdown,
)
from ops.scripts.registry.source_substance_cohort_classify import build_report
from tests.cli_test_runtime import invoke_cli_main
from tests.minimal_vault_runtime import seed_minimal_vault

pytestmark = [
    pytest.mark.public,
    pytest.mark.report_contract,
    pytest.mark.default_test_boundary,
]


class RemediationSurfaceTests(unittest.TestCase):
    def test_review_surface_manifest_counts_public_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            (vault / "docs").mkdir(exist_ok=True)
            (vault / "docs" / "note.md").write_text("# note\n", encoding="utf-8")
            manifest = build_manifest(vault)
            self.assertEqual(manifest["status"], "pass")
            self.assertGreaterEqual(manifest["surfaces"]["docs"]["file_count"], 1)
            self.assertIn("## Recommended commands", render_markdown(manifest))

    def test_review_surface_outputs_are_written_under_tmp_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            before = {path for path in vault.rglob("*") if path.is_file()}

            self.assertEqual(review_surface_manifest_main(["--vault", str(vault)]), 0)

            written = {path for path in vault.rglob("*") if path.is_file()} - before
            self.assertEqual(
                {path.relative_to(vault).as_posix() for path in written},
                {DEFAULT_JSON_OUT, DEFAULT_MD_OUT},
            )
            self.assertTrue(DEFAULT_JSON_OUT.startswith("tmp/"))
            self.assertTrue(DEFAULT_MD_OUT.startswith("tmp/"))

    def test_review_surface_writes_the_paths_it_checked(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            before = set(vault.rglob("*"))

            review_surface_manifest_main(
                ["--vault", str(vault), "--json-out", str(Path("tmp/sub/one.json")), "--md-out", "tmp/./scope.md"]
            )

            written = {path for path in set(vault.rglob("*")) - before if path.is_file()}
            self.assertEqual(
                {path.relative_to(vault).as_posix() for path in written},
                {"tmp/sub/one.json", "tmp/scope.md"},
            )

    def test_review_surface_does_not_respell_the_name_of_an_output(self) -> None:
        if os.name != "posix":
            self.skipTest("a backslash separates folders here")
        composed, decomposed = "\u00e9", "e\u0301"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            folder = vault / "tmp"
            folder.mkdir(parents=True)
            seed_minimal_vault(vault)
            (folder / f"{composed}.json").write_text("kept", encoding="utf-8")
            if (folder / f"{decomposed}.json").exists():
                self.skipTest("both forms of a letter are one name here")
            for json_out, md_out in (
                (f"tmp/{decomposed}.json", f"tmp/{decomposed}.md"),
                ("tmp/a\\b.json", "tmp/ a .md"),
            ):
                with self.subTest(json_out=json_out):
                    before = set(os.listdir(folder))
                    result = invoke_cli_main(
                        review_surface_manifest_main,
                        ["--vault", str(vault), "--json-out", json_out, "--md-out", md_out],
                    )
                    self.assertEqual(result.stdout.splitlines(), [json_out, md_out])
                    self.assertEqual(
                        set(os.listdir(folder)) - before, {json_out.removeprefix("tmp/"), md_out.removeprefix("tmp/")}
                    )
            self.assertEqual((folder / f"{composed}.json").read_text(encoding="utf-8"), "kept")

    def test_review_surface_refuses_outputs_outside_tmp_or_in_one_file(self) -> None:
        refused = {
            "stay under tmp/": (
                ("ops/reports/review-surface-manifest.json", DEFAULT_MD_OUT),
                ("build/review-surface-manifest.json", DEFAULT_MD_OUT),
                (DEFAULT_JSON_OUT, "docs/REVIEW_SCOPE.md"),
                (DEFAULT_JSON_OUT, "tmp/../docs/REVIEW_SCOPE.md"),
                (DEFAULT_JSON_OUT, "tmp\\..\\docs\\REVIEW_SCOPE.md"),
                *([("tmp\\one.json", DEFAULT_MD_OUT)] if os.name == "posix" else []),  # Next to tmp/.
                (DEFAULT_JSON_OUT, "tmp"),
                (DEFAULT_JSON_OUT, "../scope.md"),
            ),
            "must be a .json file": (
                ("tmp/one.md", "tmp/one.md"),
                ("tmp/one.md", "tmp/sub/../One.md"),
                ("tmp/one", "tmp/two.md"),
            ),
            "must be a .md file": (
                ("tmp/one.json", "tmp/one.json"),
                ("tmp/one.json", "tmp/one.json."),
            ),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            # One file to APFS: "e" with an accent, and "e" followed by one.
            refused["must be a .json file"] += (
                (str(vault / "tmp" / "\u00e9"), str(vault / "tmp" / "e\u0301")),
            )
            before = set(vault.rglob("*"))
            for message, cases in refused.items():
                for json_out, md_out in cases:
                    with self.subTest(json_out=json_out, md_out=md_out):
                        with self.assertRaisesRegex(ReviewSurfaceOutputContractError, message):
                            review_surface_manifest_main(
                                ["--vault", str(vault), "--json-out", json_out, "--md-out", md_out]
                            )
                        self.assertEqual(set(vault.rglob("*")), before)

    def test_review_surface_follows_links_before_it_checks_an_output(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            (vault / "docs").mkdir(exist_ok=True)
            (vault / "tmp").mkdir()
            try:
                (vault / "tmp" / "linked").symlink_to(vault / "docs", target_is_directory=True)
                (vault / "tmp" / "scope.md").symlink_to(vault / "tmp" / "scope.json")
            except (NotImplementedError, OSError):
                self.skipTest("symlinks are not available here")
            before = set(vault.rglob("*"))
            for md_out, message in (("tmp/linked/scope.md", "stay under tmp/"), ("tmp/scope.md", "must be a .md file")):
                with self.subTest(md_out=md_out):
                    with self.assertRaisesRegex(ReviewSurfaceOutputContractError, message):
                        review_surface_manifest_main(
                            ["--vault", str(vault), "--json-out", "tmp/scope.json", "--md-out", md_out]
                        )
                    self.assertEqual(set(vault.rglob("*")), before)

    def test_system_log_split_writes_events_and_decision_stub(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            log_path = vault / "system" / "system-log.md"
            log_path.parent.mkdir(parents=True)
            log_path.write_text(
                "\n".join(
                    [
                        "---",
                        "title: System Log",
                        "---",
                        "",
                        "# System Log",
                        "",
                        "---",
                        "",
                        "## [2026-06-20 12:00] bootstrap | First entry",
                        "",
                        "body",
                    ]
                ),
                encoding="utf-8",
            )
            result = migrate_system_log(vault)
            self.assertEqual(result["status"], "migrated")
            self.assertEqual(result["migrated_count"], 1)
            self.assertIn("# System Log", log_path.read_text(encoding="utf-8"))
            events = (vault / "system" / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(events), 1)
            payload = json.loads(events[0])
            self.assertEqual(
                payload["heading"],
                "[2026-06-20 12:00] bootstrap | First entry",
            )
            self.assertTrue((vault / "system" / "decision-log.md").is_file())

    def test_source_substance_cohort_classify_retains_unlinked_weak_pages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            wiki = vault / "wiki"
            wiki.mkdir(parents=True, exist_ok=True)
            raw = vault / "raw" / "weak.md"
            raw.write_text("synthetic source text\n", encoding="utf-8")
            page = wiki / "source--weak-2026-05-29.md"
            page.write_text(
                "\n".join(
                    [
                        "---",
                        'created: "2026-06-17"',
                        'raw_path: "raw/weak.md"',
                        'route_decision: "keep_source_only_seed"',
                        "---",
                        "",
                        "# Weak source",
                        "",
                        "## Summary",
                        "Weak source repeats the title without source-specific facts.",
                        "",
                        "## Key points",
                        "- Weak source",
                        "- one",
                        "- two",
                        "- three",
                        "",
                        "## Limitations / caveats",
                        "- snapshot caveat only",
                        "",
                        "## Open questions",
                        "- none",
                    ]
                ),
                encoding="utf-8",
            )
            report = build_report(vault)
            entry = next(
                item
                for item in report["entries"]
                if item["page"] == "wiki/source--weak-2026-05-29.md"
            )
            self.assertEqual(entry["remediation_route"], "retained_operator_review")
            self.assertEqual(entry["created"], "2026-06-17")
            self.assertEqual(entry["filename_date"], "2026-05-29")
            self.assertIsNone(entry["ingest_cohort"])
