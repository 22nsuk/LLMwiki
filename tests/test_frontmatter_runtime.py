from __future__ import annotations

import json
import re
import tempfile
import unittest
from itertools import combinations_with_replacement, product
from pathlib import Path

from ops.scripts.core.frontmatter_runtime import (
    UnreadableFrontmatterError,
    parse_frontmatter,
    read_page_frontmatter,
    validate_frontmatter,
    validate_frontmatter_metadata,
    validate_frontmatter_pending_required_fields,
    validate_source_frontmatter_against_registry,
)
from ops.scripts.core.policy_runtime import load_policy
from ops.scripts.core.yaml_runtime import parse_frontmatter_fields, parse_simple_yaml
from ops.scripts.eval.wiki_eval import evaluate
from ops.scripts.eval.wiki_lint import lint
from ops.scripts.eval.wiki_stage2_eval import evaluate as evaluate_stage2
from ops.scripts.registry.raw_markdown_runtime import split_frontmatter
from tests.minimal_vault_runtime import REPO_ROOT, seed_minimal_vault


class FrontmatterRuntimeTest(unittest.TestCase):
    def test_parse_frontmatter_supports_mapping_and_empty_blocks(self) -> None:
        self.assertEqual(
            parse_frontmatter("---\ntitle: Probe\ncount: 2\n---\n# Body\n"),
            {"title": "Probe", "count": 2},
        )
        self.assertEqual(parse_frontmatter("---\n---\n# Body\n"), {})
        self.assertIsNone(parse_frontmatter("# No frontmatter\n"))

    def test_parse_frontmatter_rejects_invalid_blocks(self) -> None:
        with self.assertRaisesRegex(ValueError, "unterminated frontmatter block"):
            parse_frontmatter("---\ntitle: Broken\n# Body\n")

        with self.assertRaisesRegex(ValueError, "must be a mapping"):
            parse_frontmatter("---\n- item\n---\n# Body\n")

    def test_every_reader_agrees_on_the_metadata_and_where_the_body_starts(self) -> None:
        body = "\n# Page\n\ntitle: from the body\n\n---\n\nMore text.\n"
        cases = {
            "plain block": ("---\ntitle: A\n---\n", {"title": "A"}),
            "empty block": ("---\n---\n", {}),
            "spacing after the delimiters": ("--- \ntitle: A\n---\u00a0 \n", {"title": "A"}),
            "YAML comment after a value": ("---\ntitle: A # note\n---\n", {"title": "A"}),
            "dashes inside a block string": (
                "---\nsummary: |\n  before\n  ---\n  after\ntitle: A\n---\n",
                {"summary": "before\n---\nafter\n", "title": "A"},
            ),
            "fields that share an indentation": (
                "---\n  title: A\n  tags: [x, y]\n---\n",
                {"title": "A", "tags": ["x", "y"]},
            ),
            "an indented first field": ("---\n  title: A\ntags: [x]\n---\n", {"title": "A", "tags": ["x"]}),
            "an indented first field with an indented comment": (
                "---\n  title: A\n  # note\nsource: x\n---\n",
                {"title": "A", "source": "x"},
            ),
            "a tab before the only field": ("---\n\ttitle: A\n\t\n---\n", {"title": "A"}),
            "an indented first field with a list": (
                "---\n  tags:\n    - x\n    - y\nsource: z\n---\n",
                {"tags": ["x", "y"], "source": "z"},
            ),
            "an indented first field with a long value": (
                '---\n  title: "A\nB"\nsource: x\n---\n',
                {"title": "A B", "source": "x"},
            ),
            "a comment between fields that share an indentation": (
                "---\n  title:\n# note\n  source: x\n---\n",
                {"title": None, "source": "x"},
            ),
            "a tab on a blank line": ("---\n\t\ntitle: A\n\t\n---\n", {"title": "A"}),
            # Only spacing outside the values is passed over.
            "a tab above, kept blank lines below": (
                "---\n\t\nnote: |+\n  text\n\n    \n---\n",
                {"note": "text\n\n  \n"},
            ),
            "kept blank lines, then a tab": ("---\nnote: |+\n  text\n\n\t\n\n---\n", {"note": "text\n\n"}),
            "a tab inside a kept block string": (
                "---\n\t\nnote: |+\n  text\n  \t\n\t\n---\n",
                {"note": "text\n\t\n"},
            ),
            "line separators in a value": (
                '---\ntitle: "a\u2028b\u2029c"\n---\n',
                {"title": "a\u2028b\u2029c"},
            ),
            "block string at the end": ("---\nsummary: |\n  text\n---\n", {"summary": "text\n"}),
            "no block": ("", {}),
            "indented code block": ("    ---\n    title: shown as code\n    ---\n", {}),
        }
        for name, (header, expected) in cases.items():
            text = header + body
            has_block = header.startswith("---")
            with self.subTest(case=name):
                self.assertEqual(read_page_frontmatter(text), (expected, body if has_block else text))
                self.assertEqual(split_frontmatter(text), (has_block, expected, body if has_block else text))
                self.assertEqual(parse_frontmatter(text), expected if has_block else None)

    def test_a_line_that_holds_nothing_does_not_change_how_a_header_is_read(self) -> None:
        # Each header is a list of fields, and each field a list of lines.
        headers = [
            [["title: A"], ["tags: [x]"]],
            [["  title: A"], ["  tags: [x]"]],
            [["  title: A"], ["tags:", "- x"]],
            [["  title: A"]],
            [["\ttitle: A"], ["tags: [x]"]],
            [["  tags:", "    - x"], ["source: z"]],
            [["title:"], ["source: x"]],
            [["note: |", "  a", "", "  # b"], ["source: x"]],
            [["  note: >", "    a", "    b"], ["source: x"]],
            [['  title: "A', 'B"'], ["source: x"]],
            [["list: [a,", "b]"], ["map:", "  key: value"]],
            # Refused, and so with every line that holds nothing.
            [["  title:"], ["  source: x"], ["tags: [y]"]],
            [["\ttitle: A"], ["\ttags: [x]"]],
            [["title: A: b"], ["source: x"]],
            [["- item"]],
        ]
        blank = ["  ", "\t", " \t ", "\u00a0"]
        comments = ["# note", "   # note", "\t# note", "# key: value"]

        def reading(lines: list[str]) -> object:
            try:
                return parse_frontmatter_fields(lines)
            except ValueError:
                return "refused"

        def inserts(place: int) -> list[str]:
            # Under a field, an indented comment may be text of a block string.
            return ["", *blank, *(comments if place == 0 else ["# note"])]

        for fields in headers:
            expected = reading([line for field in fields for line in field])
            for one, other in combinations_with_replacement(range(len(fields) + 1), 2):
                for at_one, at_other in product(inserts(one), inserts(other)):
                    parts = [*fields[:one], [at_one], *fields[one:other], [at_other], *fields[other:]]
                    with self.subTest(fields=fields, places=(one, other), inserted=(at_one, at_other)):
                        self.assertEqual(reading([line for part in parts for line in part]), expected)

    def test_a_header_is_read_with_all_its_fields_or_refused(self) -> None:
        # PyYAML ends a line, and so a comment, at each of these. A page has one line there.
        breaks = ["\n", "\u2028", "\u2029", "\x85"]
        # To YAML only spaces and tabs are spacing. Behind anything else "#" is a part of a name.
        above = ["# note", "\t# note: x", "\t", "\u00a0", "", "\u00a0#tag: keep", "\u3000# tag: keep", "\u00a0tag: keep"]
        first = ["title: A", "  title: A", "\ttitle: A", "\u00a0title: A", " \u00a0title: A", "  tags: [x]"]
        second = ["source: x", "  source: x"]

        def reading(text: str, *, for_rewrite: bool = False) -> object:
            try:
                return parse_simple_yaml(text, for_rewrite=for_rewrite)
            except ValueError:
                return "refused"

        def fields_of(*parts: str) -> dict[str, object]:
            """Read each part by itself, so that no part can hide another."""
            shown = [part.strip(" \t") for part in parts if part.strip()]
            return {name: value for part in shown for name, value in parse_simple_yaml(part).items()}

        wrong = []
        repaired = 0
        for odd, one, field, other, last in product(above, breaks, first, breaks, second):
            header = f"{odd}{one}{field}{other}{last}"
            by_itself = reading(f"{header}\n")
            try:
                read: object = parse_frontmatter_fields(header.split("\n"))
            except ValueError:
                read = "refused"
            repaired += by_itself == "refused" and read != "refused"
            if read != (by_itself if by_itself != "refused" or read == "refused" else fields_of(odd, field, last)):
                wrong.append((header, read))
            # What is read for a rewrite is written back, so nothing is repaired there.
            try:
                read = parse_frontmatter_fields(header.split("\n"), for_rewrite=True)
            except ValueError:
                read = "refused"
            if read != reading(f"{header}\n", for_rewrite=True):
                wrong.append((header, "for a rewrite", read))
        self.assertEqual(wrong, [])
        self.assertGreater(repaired, 100)

    def test_a_header_that_cannot_be_read_is_refused_and_never_taken_for_none(self) -> None:
        block = "---\ntitle: A\n---\n"
        cases = {
            "byte order mark": "\ufeff" + block,
            "blank line above": "\n" + block,
            "zero-width space after the dashes": "---\u200b\ntitle: A\n---\n",
            "three spaces before the dashes": "   " + block,
            "no closing delimiter": "---\ntitle: A\n",
            "indented closing delimiter": "---\ntitle: A\n  ---\n",
            "invalid YAML": "---\ntitle: A: b\n---\n",
            "an indented first field that could hold the next": "---\n  title:\n  source: x\ntags: [y]\n---\n",
            "an indented first field and a line that is text or a comment": (
                "---\n  note: |\n  # note\nsource: x\n---\n"
            ),
            "a comment or text of a block string": "---\nnote: |\n\t# text\nsource: x\n---\n",
            "a tab inside a block string": "---\nnote: |\n  a\n\t\n  b\n---\n",
            "a form feed in a value": '---\ntitle: "a\x0cb"\n---\n',
            "a list, not a mapping": "---\n- item\n---\n",
            # PyYAML answers these with errors of its own kinds, not YAMLError.
            "a value that is no boolean": "---\ntitle: !!bool maybe\n---\n",
            "a number without digits": "---\ntitle: !!int\n---\n",
            "a value that is no timestamp": "---\ntitle: !!timestamp soon\n---\n",
            "nesting without end": "---\ntitle: " + "[" * 3000 + "\n---\n",
        }
        for name, header in cases.items():
            with self.subTest(case=name):
                text = header + "\nBody.\n"
                with self.assertRaises(UnreadableFrontmatterError):
                    read_page_frontmatter(text)
                self.assertFalse(split_frontmatter(text)[0])

    def test_the_body_keeps_its_line_breaks(self) -> None:
        for body in ("a\r\nb\r\n", "a\rb", "a\u2028b\x85c\x0cd\n", "", "\n\n"):
            for header in ("---\ntitle: A\n---\n", "---\r\ntitle: A\r\n---\r\n"):
                with self.subTest(body=body, header=header):
                    self.assertEqual(read_page_frontmatter(header + body), ({"title": "A"}, body))
        self.assertEqual(read_page_frontmatter("---\ntitle: A\n---"), ({"title": "A"}, ""))

    def test_pages_with_invalid_yaml_do_not_stop_the_lint_of_the_others(self) -> None:
        damaged = {"concept--colon.md": "Recorded: Title", "concept--tag.md": "!!bool maybe"}
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            for name, value in damaged.items():
                (vault / "wiki" / name).write_text(
                    f"---\ntitle: {value}\n---\n\n# {name}\n", encoding="utf-8"
                )

            issues = [issue for issue in lint(vault)["errors"] if issue["type"] == "invalid_frontmatter"]

            self.assertEqual({Path(issue["page"]).name for issue in issues}, set(damaged))
            for issue in issues:
                self.assertIn("not valid YAML", issue["detail"])

    def test_a_value_of_any_kind_is_reported_and_stops_no_check(self) -> None:
        # JSON has no date, bytes, set, infinity or list that holds itself, and a list is no key to look up.
        values = (
            "[a, b]", "{a: b}", "&own [*own]", "&own {a: *own}", "!!set {a, b}", "!!binary aGk=",
            "!!timestamp 2026-01-02", "{!!timestamp 2026-01-02: a}", ".nan", "[-.inf]", "12",
        )
        fields = {
            "page_type": "source", "corpus": "wiki", "created": '"2026-01-02"', "source_type": "article",
            "aliases": "[a]", "tags": "[a]", "source_count": "1",
        }
        for name in fields:
            with self.subTest(field=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                for number, value in enumerate(values):
                    for kind, link in (("source", "synthesis"), ("synthesis", "source"), ("concept", "source")):
                        held = {**fields, "page_type": kind, name: value}
                        header = "".join(f"{field}: {text}\n" for field, text in held.items())
                        (vault / f"wiki/{kind}--{number}.md").write_text(
                            f"---\n{header}---\n# A\n\n## Related pages\n- [[{link}--{number}]]\n", encoding="utf-8"
                        )

                reports = [lint(vault), evaluate(vault), evaluate_stage2(vault)]
                json.dumps(reports, ensure_ascii=False, allow_nan=False).encode("utf-8")

                pages = {issue["page"] for issue in reports[0]["errors"] if issue["type"].startswith("frontmatter_")}
                # A few of the values are right for a list of names or for a number.
                self.assertGreaterEqual(len([page for page in pages if "/source--" in page]), len(values) - 2)

    def test_a_number_too_long_to_be_written_is_refused_in_any_base(self) -> None:
        for number in ("9" * 5000, "0x" + "f" * 5000):
            with self.subTest(number=number[:3]), self.assertRaises(ValueError):
                parse_frontmatter(f"---\ncount: {number}\n---\n")

    def test_an_escaped_surrogate_pair_is_one_character_and_half_of_one_is_refused(self) -> None:
        self.assertEqual(parse_simple_yaml(r'{title: "\uD83D\uDE00", "\uD83D\uDE00": a}'), {"title": "\U0001f600", "\U0001f600": "a"})
        for text in (r'title: "\uD800"', r'aliases: ["a\uDE00"]', r'"\uD83D": a', r'title: "\uDE00\uD83D"'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "half a surrogate pair at line 1"):
                parse_simple_yaml(text)

    def test_an_indented_first_field_may_hold_itself(self) -> None:
        for value in ("&own [*own]", "&own {again: *own}", "&own\n    - *own"):
            with self.subTest(value=value):
                metadata = parse_frontmatter(f"---\n  aliases: {value}\ntitle: A\n---\n") or {}

                self.assertEqual(metadata["title"], "A")
                held = metadata["aliases"]
                self.assertIs(held[0] if isinstance(held, list) else held["again"], held)

    def test_only_the_shared_module_matches_a_frontmatter_delimiter(self) -> None:
        # Four modules once found the block with a pattern of their own and
        # read other values than the shared reader. Dashes that a module
        # writes, or splits a log at, are not anchored to the start of a text.
        own_pattern = re.compile(r"(?:\\A|\^)-{3}|startswith\(\s*[\"']-{3}")
        offenders = [
            path.relative_to(REPO_ROOT).as_posix()
            for root in ("ops/scripts", "tools")
            for path in sorted((REPO_ROOT / root).rglob("*.py"))
            if own_pattern.search(path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_validate_frontmatter_applies_conditional_rules(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy, _ = load_policy(vault)
            contract = policy["frontmatter_contract"]

            path = vault / "wiki" / "source--research.md"
            frontmatter = {
                "title": "Research Source",
                "page_type": "source",
                "corpus": "wiki",
                "registry_id": "R-200",
                "raw_path": "raw/research.pdf",
                "source_type": "domain-research-paper",
                "domain": "research",
                "aliases": ["source--research"],
                "tags": ["corpus/wiki", "type/source"],
            }

            issues = validate_frontmatter(vault, path, "source--research", frontmatter, contract)
            self.assertIn("missing_frontmatter_field", {issue["type"] for issue in issues})

            frontmatter["research_mode"] = "invalid"
            issues = validate_frontmatter(vault, path, "source--research", frontmatter, contract)
            value_issue = next(issue for issue in issues if issue["type"] == "frontmatter_value_mismatch")
            self.assertEqual(
                value_issue["detail"]["research_mode"]["expected_one_of"],
                ["experiment", "model", "reference"],
            )

    def test_validate_frontmatter_metadata_checks_aliases_and_tags(self) -> None:
        contract = {
            "metadata_review": {
                "require_alias_stem": True,
                "required_tag_templates": ["corpus/{corpus}", "type/{page_type}", "research/{research_mode}"],
                "source_page_slug": {
                    "ascii_summary_slug_pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
                    "disallowed_slug_substrings": ["intake-w-"],
                },
            }
        }
        frontmatter = {
            "page_type": "source",
            "corpus": "wiki",
            "aliases": ["alias-only"],
            "tags": ["corpus/wiki"],
        }

        issues = validate_frontmatter_metadata(frontmatter, "source--fake", contract)
        issue_types = {issue["type"] for issue in issues}
        self.assertIn("frontmatter_alias_missing_stem", issue_types)
        tag_issue = next(issue for issue in issues if issue["type"] == "frontmatter_tag_mismatch")
        self.assertEqual(tag_issue["detail"]["missing_tags"], ["type/source"])

    def test_validate_frontmatter_metadata_flags_noncanonical_source_slug(self) -> None:
        contract = {
            "metadata_review": {
                "require_alias_stem": True,
                "required_tag_templates": ["corpus/{corpus}", "type/{page_type}"],
                "source_page_slug": {
                    "ascii_summary_slug_pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$",
                    "disallowed_slug_substrings": ["intake-w-"],
                },
            }
        }
        frontmatter = {
            "page_type": "source",
            "corpus": "wiki",
            "aliases": ["source--한글-제목-2026-04-21"],
            "tags": ["corpus/wiki", "type/source"],
        }

        issues = validate_frontmatter_metadata(frontmatter, "source--한글-제목-2026-04-21", contract)

        naming_issue = next(issue for issue in issues if issue["type"] == "noncanonical_source_page_slug")
        self.assertEqual(naming_issue["detail"]["slug"], "한글-제목")
        self.assertIn("slug_not_ascii_summary", naming_issue["detail"]["violations"])

    def test_validate_frontmatter_pending_required_fields_warns_before_required_cutover(self) -> None:
        schema_versioning = {
            "artifact_contract_version": 1,
            "frontmatter_contract_version": 1,
            "frontmatter_field_rollouts": [
                {
                    "field": "created",
                    "status": "optional_before_required",
                    "severity": "warn",
                    "applies_to_page_types": ["source"],
                    "introduced_on": "2026-04-18",
                    "required_after": None,
                    "migration": "Backfill after review.",
                    "rationale": "Surface migration debt before hard requirement.",
                }
            ],
        }

        issues = validate_frontmatter_pending_required_fields(
            {"page_type": "source"},
            schema_versioning,
        )

        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["type"], "frontmatter_field_pending_required")
        self.assertEqual(issues[0]["detail"]["missing_field"], "created")
        self.assertEqual(issues[0]["detail"]["frontmatter_contract_version"], 1)
        self.assertEqual(issues[0]["detail"]["artifact_contract_version"], 1)
        self.assertEqual(
            validate_frontmatter_pending_required_fields(
                {"page_type": "source", "created": "2026-04-18"},
                schema_versioning,
            ),
            [],
        )

    def test_policy_accepts_concept_taxonomy_optional_frontmatter_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy, _ = load_policy(vault)
            contract = policy["frontmatter_contract"]

            path = vault / "wiki" / "concept--taxonomy.md"
            frontmatter = {
                "title": "Taxonomy Concept",
                "page_type": "concept",
                "corpus": "wiki",
                "canonical": True,
                "aliases": ["concept--taxonomy"],
                "tags": ["corpus/wiki", "type/concept"],
                "topic_area": "AI",
                "topic_subarea": "capability validation",
                "primary_lens": "evidence type before capability narrative",
                "jurisdiction_scope": ["global"],
                "concept_role": "canonical_lens",
            }

            issues = validate_frontmatter(vault, path, "concept--taxonomy", frontmatter, contract)
            self.assertEqual(issues, [])

    def test_policy_accepts_source_route_optional_frontmatter_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy, _ = load_policy(vault)
            contract = policy["frontmatter_contract"]

            path = vault / "wiki" / "source--route.md"
            frontmatter = {
                "title": "Route Source",
                "page_type": "source",
                "corpus": "wiki",
                "registry_id": "W-999",
                "raw_path": "raw/fake.pdf",
                "source_type": "news-snapshot",
                "domain": "ai-adoption",
                "aliases": ["source--route"],
                "tags": ["corpus/wiki", "type/source"],
                "primary_concept": "concept--example-workflow-redesign-before-adoption",
                "primary_lens": "workflow redesign before adoption headline",
                "authority_class": "supporting_evidence",
                "route_decision": "absorb_existing_concept",
            }

            issues = validate_frontmatter(vault, path, "source--route", frontmatter, contract)
            self.assertEqual(issues, [])

    def test_validate_source_frontmatter_against_registry_accepts_locator_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy, _ = load_policy(vault)
            contract = policy["frontmatter_contract"]

            frontmatter = {
                "corpus": "wiki",
                "registry_id": "R-100",
                "raw_path": "./raw/fake.pdf",
                "source_type": "news-snapshot",
                "domain": "fake",
            }
            registry_entry = {
                "target_page": "source--fake",
                "corpus": "wiki",
                "registry_id": "R-100",
                "storage_path": "raw/fake.pdf",
                "path_aliases": ["./raw/fake.pdf", "raw\\fake.pdf"],
                "type": "news-snapshot",
                "domain": "fake",
            }

            issues = validate_source_frontmatter_against_registry(
                "source--fake",
                frontmatter,
                registry_entry,
                contract,
            )
            self.assertEqual(issues, [])

    def test_validate_source_frontmatter_against_registry_reports_mismatches(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy, _ = load_policy(vault)
            contract = policy["frontmatter_contract"]

            frontmatter = {
                "corpus": "system",
                "registry_id": "R-100",
                "raw_path": "raw/other.pdf",
                "source_type": "domain-research-paper",
                "domain": "other",
            }
            registry_entry = {
                "target_page": "source--fake",
                "corpus": "wiki",
                "registry_id": "R-100",
                "storage_path": "raw/fake.pdf",
                "type": "news-snapshot",
                "domain": "fake",
            }

            issues = validate_source_frontmatter_against_registry(
                "source--fake",
                frontmatter,
                registry_entry,
                contract,
            )
            self.assertEqual(len(issues), 1)
            self.assertEqual(issues[0]["type"], "source_frontmatter_registry_mismatch")
            self.assertIn("corpus", issues[0]["detail"])
            self.assertIn("raw_path", issues[0]["detail"])
            self.assertIn("source_type", issues[0]["detail"])
            self.assertIn("domain", issues[0]["detail"])


if __name__ == "__main__":
    unittest.main()
