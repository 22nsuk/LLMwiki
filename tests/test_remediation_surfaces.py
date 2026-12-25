from __future__ import annotations

import json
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
    validate_review_surface_output_paths,
)
from ops.scripts.registry.source_substance_cohort_classify import build_report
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

    def test_review_surface_rejects_output_paths_outside_tmp(self) -> None:
        for outputs in (
            {"json_out": "ops/reports/review-surface-manifest.json", "md_out": DEFAULT_MD_OUT},
            {"json_out": "build/review-surface-manifest.json", "md_out": DEFAULT_MD_OUT},
            {"json_out": DEFAULT_JSON_OUT, "md_out": "docs/REVIEW_SCOPE.md"},
            {"json_out": DEFAULT_JSON_OUT, "md_out": "tmp/../docs/REVIEW_SCOPE.md"},
        ):
            with (
                self.subTest(**outputs),
                self.assertRaises(ReviewSurfaceOutputContractError),
            ):
                validate_review_surface_output_paths(**outputs)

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
