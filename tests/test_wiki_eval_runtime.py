from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.eval.wiki_eval import evaluate
from tests.minimal_vault_runtime import seed_minimal_vault
from tests.test_source_page_substance_runtime import cohort_336_fingerprint_source_text


def _fixed_context() -> RuntimeContext:
    return RuntimeContext(
        display_timezone=dt.UTC,
        clock=lambda: dt.datetime(2026, 4, 15, 3, 45, tzinfo=dt.UTC),
    )


def _page_results(report: dict, page_path: Path) -> dict[str, bool]:
    page_report = next(item for item in report["pages"] if item["page"] == page_path.as_posix())
    return {result["eval"]: result["pass"] for result in page_report["results"]}


class WikiEvalRuntimeTest(unittest.TestCase):
    def test_evaluate_passes_on_minimal_vault_and_reports_page_specific_evals(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            report = evaluate(vault, context=_fixed_context())

            self.assertEqual(report["status"], "pass")
            self.assertEqual(report["generated_at"], "2026-04-15T03:45:00Z")
            self.assertEqual(report["total_score"], report["max_score"])

            source_results = _page_results(report, vault / "wiki" / "source--fake.md")
            synthesis_results = _page_results(report, vault / "wiki" / "synthesis--fake.md")

            self.assertTrue(source_results["frontmatter_contract"])
            self.assertTrue(source_results["source_page_substance"])
            self.assertTrue(synthesis_results["decisionability"])

    def test_evaluate_flags_missing_decisionability_on_synthesis_pages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            synthesis_path = vault / "wiki" / "synthesis--fake.md"
            synthesis_path.write_text(
                synthesis_path.read_text(encoding="utf-8").replace("## Decision / takeaway\n- x\n", ""),
                encoding="utf-8",
            )

            report = evaluate(vault)

            self.assertEqual(report["status"], "fail")
            synthesis_results = _page_results(report, synthesis_path)
            self.assertFalse(synthesis_results["decisionability"])

    def test_a_page_with_invalid_yaml_does_not_stop_the_evaluation_of_the_others(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            damaged = vault / "wiki" / "concept--tag.md"
            damaged.write_text("---\ntitle: !!bool maybe\n---\n\n# Tag\n", encoding="utf-8")

            report = evaluate(vault, context=_fixed_context())

            self.assertEqual(report["status"], "fail")
            self.assertFalse(_page_results(report, damaged)["frontmatter_contract"])
            self.assertTrue(
                _page_results(report, vault / "wiki" / "source--fake.md")["frontmatter_contract"]
            )

    def test_decision_body_requires_content_and_allows_reasoned_abstention(self) -> None:
        cases = [
            ("\n", False),
            ("  \n- \n", False),
            ("<!-- draft decision -->\n", False),
            ("보류: 표본이 부족하므로 추가 비교가 필요하다.\n", True),
        ]
        for body, expected in cases:
            with self.subTest(body=body), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                path = vault / "wiki" / "synthesis--fake.md"
                path.write_text(path.read_text().replace(
                    "## Decision / takeaway\n- x\n",
                    "## Decision / takeaway\n" + body,
                ))
                report = evaluate(vault, context=_fixed_context())
                self.assertEqual(_page_results(report, path)["decisionability"], expected)

    def test_decisionability_ignores_headings_inside_html_comments(self) -> None:
        cases = [
            ("## Decision / takeaway\n<!-- old recommendation\n# Archived\ndraft\n-->\n", False),
            ("## Decision / takeaway\n<!-- old recommendation\n## Archived\ndraft\n-->\n", False),
            (
                "## Decision / takeaway\n<!--\n## Archived\ndraft\n-->\n"
                "보류: 표본이 부족하므로 추가 비교가 필요하다.\n",
                True,
            ),
            ("<!--\n## Decision / takeaway\nDiscarded decision.\n-->\n", False),
        ]
        for section, expected in cases:
            with self.subTest(section=section), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                paths = [vault / "wiki" / f"{prefix}--fake.md" for prefix in ("synthesis", "query")]
                for path in paths:
                    path.write_text(
                        path.read_text(encoding="utf-8").replace("## Decision / takeaway\n- x\n", section),
                        encoding="utf-8",
                    )

                report = evaluate(vault, context=_fixed_context())

                self.assertEqual(report["status"], "pass" if expected else "fail")
                for path in paths:
                    with self.subTest(page=path.name):
                        self.assertEqual(_page_results(report, path)["decisionability"], expected)

    def test_evaluate_rejects_cohort_fingerprint_source_page(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            cohort_path = vault / "wiki" / "source--weak-cohort-2026-05-29.md"
            cohort_path.write_text(
                cohort_336_fingerprint_source_text("Cohort fingerprint source"),
                encoding="utf-8",
            )

            report = evaluate(vault, context=_fixed_context())

            self.assertEqual(report["status"], "fail")
            cohort_results = _page_results(report, cohort_path)
            self.assertFalse(cohort_results["source_page_substance"])

    def test_evaluate_short_circuits_on_duplicate_stems(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)

            duplicate_path = vault / "system" / "source--fake.md"
            duplicate_path.write_text(
                """---
title: "Duplicate"
page_type: "source"
corpus: "system"
aliases:
  - "source--fake"
tags:
  - "corpus/system"
  - "type/source"
---

# Duplicate
""",
                encoding="utf-8",
            )

            report = evaluate(vault, context=_fixed_context())

            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["generated_at"], "2026-04-15T03:45:00Z")
            self.assertEqual(report["max_score"], 0)
            self.assertEqual(report["pages"], [])
            self.assertEqual(report["errors"][0]["type"], "duplicate_page_stem")
            self.assertIn("source--fake", report["errors"][0]["detail"])


if __name__ == "__main__":
    unittest.main()
