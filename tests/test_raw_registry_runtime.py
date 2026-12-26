from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path

import yaml

from ops.scripts.core.frontmatter_runtime import parse_frontmatter
from ops.scripts.core.path_portability_runtime import infozip_c_locale_escape_path
from ops.scripts.core.policy_runtime import load_policy
from ops.scripts.core.registry_exceptions_runtime import (
    RawRegistryInvalidContinuationLineError,
    RawRegistryInvalidEntryHeadingError,
    RawRegistryLegacyCompactEntryError,
    RawRegistryRepeatedFieldError,
    RawRegistryYamlParseError,
)
from ops.scripts.registry.raw_registry_runtime import (
    build_raw_registry_export,
    build_registry_source_trace_resolution_map,
    enrich_registry_entries_with_inventory,
    frontmatter_line_count,
    load_registry_source_trace_resolution_state,
    parse_raw_registry_page,
    parse_raw_registry_summary_counts,
    registry_entry_locators,
)
from tests.minimal_vault_runtime import live_registry_shard_pages, seed_minimal_vault

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "raw_registry"


class RawRegistryRuntimeTest(unittest.TestCase):
    def test_multiline_field_preserves_semicolon_and_newlines(self) -> None:
        entries = parse_raw_registry_page(FIXTURES / "multiline-semicolon.md")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "Alpha; Beta\nSecond line\n")
        self.assertEqual(entries[0]["domain"], "test-domain")

    def test_legacy_compact_entry_is_explicitly_rejected(self) -> None:
        with self.assertRaisesRegex(
            RawRegistryLegacyCompactEntryError,
            "legacy compact raw registry entries are unsupported",
        ):
            parse_raw_registry_page(FIXTURES / "legacy-compact-semicolon.md")

    def test_field_given_twice_in_one_entry_is_rejected_instead_of_keeping_the_last_value(self) -> None:
        entry = "#### R-200\n- storage_path: `raw/old.pdf`\n- title: *Old*\n- status: registered-not-ingested\n"
        pages = {
            "same spelling": (entry + "- storage_path: `raw/new.pdf`\n", ["storage_path"]),
            "spelled with a capital and a space": (entry + "- Storage Path: `raw/new.pdf`\n", ["storage_path"]),
            "same value again": (entry + "- status: registered-not-ingested\n", ["status"]),
            "another entry's fields under an indented heading line": (
                entry + "  ### R-201: new item\n- storage_path: `raw/new.pdf`\n- title: *New*\n",
                ["storage_path", "title"],
            ),
            "another entry's fields under an indented comment": (
                entry + "  # R-201 goes here\n- storage_path: `raw/new.pdf`\n",
                ["storage_path"],
            ),
            # The commented-out lines are no fields; the line between them is.
            "between commented-out lines": (
                entry
                + "- # storage_path: `raw/a.pdf`\n- storage_path: `raw/new.pdf`\n- # storage_path: `raw/b.pdf`\n",
                ["storage_path"],
            ),
        }
        for label, (text, fields) in pages.items():
            with self.subTest(page=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(f"# registry\n\n{text}", encoding="utf-8")

                # Before this guard the entry was read with the last value of
                # each repeated field, and nothing said that one was dropped.
                with self.assertRaises(RawRegistryRepeatedFieldError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.registry_id, "R-200")
                self.assertEqual(ctx.exception.fields, fields)
                detail = ctx.exception.diagnostic_detail()
                self.assertEqual(detail["diagnostic_type"], "raw_registry_repeated_field")
                self.assertEqual(detail["fields"], fields)
                for field in fields:
                    self.assertIn(field, str(ctx.exception))

    def test_entry_with_invalid_yaml_is_reported_by_its_id(self) -> None:
        for value in ("!!bool maybe", "!!int", "[a, b"):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(f"# registry\n\n#### R-200\n- note:\n  part: {value}\n", encoding="utf-8")

                with self.assertRaises(RawRegistryYamlParseError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.registry_id, "R-200")

    def test_a_field_name_that_only_shows_up_again_is_not_a_repeated_field(self) -> None:
        entry = "#### R-200\n- storage_path: `raw/old.pdf`\n- title: *Old*\n"
        pages = {
            "same field in the next entry": (entry + "\n#### R-201\n- storage_path: `raw/new.pdf`\n", 2, {}),
            "field name in a block string": (
                entry + "- note: |\n    storage_path: `raw/quoted.pdf`\n",
                1,
                {"note": "storage_path: `raw/quoted.pdf`"},
            ),
            "list with the same item twice": (
                entry + "- domains:\n  - `alpha`\n  - `alpha`\n",
                1,
                {"domains": ["alpha", "alpha"]},
            ),
            # YAML reads a field line that opens with "#" as a comment, so
            # nothing is kept from it and nothing is dropped.
            "commented-out field lines": (
                entry + "- # storage_path: `raw/a.pdf`\n- # storage_path: `raw/b.pdf`\n",
                1,
                {},
            ),
            "the same comment line twice": (entry + "- # checked: by hand\n- # checked: by hand\n", 1, {}),
        }
        for label, (text, count, extra) in pages.items():
            with self.subTest(page=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(f"# registry\n\n{text}", encoding="utf-8")

                entries = parse_raw_registry_page(page)

                self.assertEqual(len(entries), count)
                self.assertEqual(entries[0]["registry_id"], "R-200")
                self.assertEqual(entries[0]["storage_path"], "raw/old.pdf")
                self.assertEqual(entries[0]["title"], "Old")
                self.assertEqual([key for key in entries[0] if key.startswith("#")], [])
                for key, value in extra.items():
                    self.assertEqual(entries[0][key], value)

    def test_invalid_registry_continuation_line_uses_typed_exception(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text("# registry\n\n#### R-200\noops\n", encoding="utf-8")

            with self.assertRaises(RawRegistryInvalidContinuationLineError) as ctx:
                parse_raw_registry_page(page)

            self.assertEqual(ctx.exception.registry_id, "R-200")

    def test_entry_heading_with_extra_text_is_rejected_instead_of_dropped(self) -> None:
        fields = (
            "- storage_path: `raw/a.pdf`\n"
            "- display_path: `raw/a.pdf`\n"
            "- status: registered-not-ingested\n"
        )
        headings = {
            "title suffix": "#### R-200: Synthetic title",
            "lowercase id": "#### r-200",
            "missing space": "####R-200",
            "closing hashes": "#### R-200 ####",
        }
        for label, heading in headings.items():
            with self.subTest(heading=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(
                    f"# registry\n\n## Registered raw sources\n{heading}\n{fields}\n#### R-201\n{fields}",
                    encoding="utf-8",
                )

                with self.assertRaises(RawRegistryInvalidEntryHeadingError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.line_number, 4)
                self.assertEqual(ctx.exception.line, heading)
                detail = ctx.exception.diagnostic_detail()
                self.assertEqual(detail["diagnostic_type"], "raw_registry_invalid_entry_heading")
                self.assertEqual(detail["line_number"], 4)
                self.assertEqual(detail["line"], heading)

    def test_frontmatter_comment_lines_are_not_entry_headings(self) -> None:
        frontmatter = (
            "---\n"
            'title: "Synthetic shard"\n'
            "#### maintained by the registry sync; do not edit by hand\n"
            'special_role: "raw-registry-shard"\n'
            "---\n"
        )
        fields = "- storage_path: `raw/a.pdf`\n- status: registered-not-ingested\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                f"{frontmatter}\n# registry\n\n## Registered raw sources\n#### R-200\n{fields}",
                encoding="utf-8",
            )

            entries = parse_raw_registry_page(page)

            self.assertEqual([entry["registry_id"] for entry in entries], ["R-200"])
            self.assertEqual(entries[0]["_entry_start_line"], 10)

            # A malformed heading in the body keeps its own line number.
            page.write_text(
                f"{frontmatter}\n# registry\n\n## Registered raw sources\n#### R-200: Synthetic title\n{fields}",
                encoding="utf-8",
            )
            with self.assertRaises(RawRegistryInvalidEntryHeadingError) as ctx:
                parse_raw_registry_page(page)
            self.assertEqual(ctx.exception.line_number, 10)
            self.assertEqual(ctx.exception.line, "#### R-200: Synthetic title")

    def test_frontmatter_with_an_indented_first_key_is_left_out_of_the_heading_check(self) -> None:
        # The frontmatter parser ignores an indentation of the first field alone,
        # so this header is a mapping. A separate boundary check read it unstripped,
        # found no mapping, and reported the comment as a damaged heading.
        frontmatter = (
            "---\n"
            '  title: "Synthetic shard"\n'
            "#### maintained by the registry sync; do not edit by hand\n"
            'special_role: "raw-registry-shard"\n'
            "---\n"
        )
        fields = "- storage_path: `raw/a.pdf`\n- status: registered-not-ingested\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                f"{frontmatter}\n# registry\n\n## Registered raw sources\n#### R-200\n{fields}",
                encoding="utf-8",
            )

            self.assertEqual(sorted(parse_frontmatter(frontmatter) or {}), ["special_role", "title"])
            entries = parse_raw_registry_page(page)

        self.assertEqual([entry["registry_id"] for entry in entries], ["R-200"])

    def test_a_comment_in_the_frontmatter_is_neither_an_entry_nor_the_summary(self) -> None:
        fields = "- storage_path: `raw/a.pdf`\n- status: registered-not-ingested\n"
        header = '---\n#### R-100\n## Summary\n#- entries: `9`\ntitle: "Synthetic shard"\n---\n'
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(f"{header}\n## Summary\n- entries: `1`\n\n## Registered\n#### R-200\n{fields}", encoding="utf-8")

            entries = parse_raw_registry_page(page)

            self.assertEqual([entry["registry_id"] for entry in entries], ["R-200"])
            self.assertEqual(entries[0]["_entry_start_line"], 12)
            self.assertEqual(parse_raw_registry_summary_counts(page), {"entries": 1})

    def test_a_line_separator_in_the_frontmatter_does_not_end_it(self) -> None:
        # One line of the page to the shared reader. YAML starts a new line, and here a document, at it.
        fields = "- storage_path: `raw/a.pdf`\n- status: registered-not-ingested\n"
        for separator in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(separator=separator), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(
                    f"---\n# about{separator}---\n#### R-100\ntitle: A\n---\n#### R-200\n{fields}", encoding="utf-8"
                )

                entries = parse_raw_registry_page(page)

                self.assertEqual([entry["registry_id"] for entry in entries], ["R-200"])
                self.assertEqual((entries[0]["_entry_start_line"], entries[0]["_entry_end_line"]), (6, 8))

    def test_frontmatter_boundary_is_the_one_the_frontmatter_parser_reads(self) -> None:
        comment = "#### maintained by the registry sync; do not edit by hand"
        headers = {
            "plain": f'---\ntitle: "Synthetic shard"\n{comment}\n---\n',
            "first key indented": f'---\n  title: "Synthetic shard"\n{comment}\nrole: "shard"\n---\n',
            "blank lines before the close": f'---\ntitle: "Synthetic shard"\n{comment}\n\n  \n---\n',
            "comment only": f"---\n{comment}\n---\n",
            "empty": "---\n---\n",
            "every key indented": f'---\n  title: "Synthetic shard"\n  {comment}\n  role: "shard"\n---\n',
            "list root": f"---\n- item\n{comment}\n---\n",
            "never closed": f'---\ntitle: "Synthetic shard"\n{comment}\n',
            "no header": f"# registry\n{comment}\n",
        }
        readable_headers = []
        for label, header in headers.items():
            with self.subTest(header=label):
                lines = header.splitlines()
                try:
                    readable = parse_frontmatter(header) is not None
                except (ValueError, yaml.YAMLError):
                    readable = False

                self.assertEqual(frontmatter_line_count(lines), len(lines) if readable else 0)
                if readable:
                    readable_headers.append(label)

        self.assertEqual(
            readable_headers,
            [
                "plain",
                "first key indented",
                "blank lines before the close",
                "comment only",
                "empty",
                "every key indented",
            ],
        )

    def test_leading_block_that_is_not_readable_frontmatter_is_still_checked(self) -> None:
        fields = "- storage_path: `raw/a.pdf`\n- status: registered-not-ingested\n"
        pages = {
            "entry between two rules": f"---\n#### R-200: Synthetic title\n{fields}---\n",
            "header never closed": f'---\ntitle: "Synthetic shard"\n\n#### R-200: Synthetic title\n{fields}',
            "byte order mark": '\ufeff---\ntitle: "Synthetic shard"\n#### R-200: Synthetic title\n---\n',
        }
        for label, content in pages.items():
            with self.subTest(page=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(content, encoding="utf-8")

                with self.assertRaises(RawRegistryInvalidEntryHeadingError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.line, "#### R-200: Synthetic title")

    def test_other_heading_levels_and_field_text_are_not_entry_headings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                "# registry\n\n"
                "## Registered raw sources\n"
                "### Family group\n"
                "##### Deeper note heading\n"
                "#### R-200\n"
                "- storage_path: `raw/a.pdf`\n"
                "- title: |\n"
                "  #### Quoted heading inside a field\n"
                "- status: registered-not-ingested\n",
                encoding="utf-8",
            )

            entries = parse_raw_registry_page(page)

        self.assertEqual([entry["registry_id"] for entry in entries], ["R-200"])
        self.assertEqual(entries[0]["title"], "#### Quoted heading inside a field\n")

    def test_indented_heading_text_under_an_open_entry_is_rejected_instead_of_read_as_a_comment(self) -> None:
        old_fields = "- storage_path: `raw/old.pdf`\n- status: registered-not-ingested\n"
        new_fields = "- storage_path: `raw/new.pdf`\n- status: registered-not-ingested\n"
        block_string = "- title: |\n    Text of the title\n"
        cases = {
            "two spaces": (old_fields, "  #### R-201: new item"),
            "four spaces": (old_fields, "    #### R-201: new item"),
            "lowercase id": (old_fields, "  #### r-201"),
            "no text": (old_fields, "  ####"),
            "first line of the entry": ("", "  #### R-201: new item"),
            "outdented from a block string": (old_fields + block_string, "  #### R-201: new item"),
        }
        for label, (fields, line) in cases.items():
            with self.subTest(line=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(
                    f"# registry\n\n## Registered raw sources\n#### R-200\n{fields}{line}\n{new_fields}",
                    encoding="utf-8",
                )

                # Read as a YAML comment, the line let the fields under it
                # replace R-200's values, and R-201 was never registered.
                with self.assertRaises(RawRegistryInvalidContinuationLineError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.registry_id, "R-200")
                self.assertEqual(ctx.exception.line, line)

    def test_heading_text_after_a_block_string_is_rejected_whatever_follows_it(self) -> None:
        # Without the heading line, the comment under it would continue the
        # block string. Whether the heading line is text must not be decided
        # by parsing the entry again without it.
        cases = {
            "comment at the text's indentation": "    # editor note\n",
            "deeper comment": "        # editor note\n",
            "blank line, then a comment": "\n    # editor note\n",
            "second heading-shaped comment": "    #### R-202: another item\n",
        }
        for label, under in cases.items():
            with self.subTest(under=label), tempfile.TemporaryDirectory() as temp_dir:
                page = Path(temp_dir) / "registry.md"
                page.write_text(
                    "# registry\n\n## Registered raw sources\n#### R-200\n"
                    "- storage_path: `raw/old.pdf`\n- status: registered-not-ingested\n"
                    "- path_aliases: |\n    raw/old-alias.pdf\n"
                    "  #### R-201: new item\n"
                    f"{under}"
                    "- storage_path: `raw/new.pdf`\n- status: registered-not-ingested\n",
                    encoding="utf-8",
                )

                with self.assertRaises(RawRegistryInvalidContinuationLineError) as ctx:
                    parse_raw_registry_page(page)

                self.assertEqual(ctx.exception.registry_id, "R-200")
                self.assertEqual(ctx.exception.line, "  #### R-201: new item")

    def test_block_string_text_and_an_indented_entry_heading_are_not_taken_for_comments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                "# registry\n\n"
                "## Registered raw sources\n"
                "#### R-200\n"
                "- storage_path: `raw/a.pdf`\n"
                "- title: |\n"
                "    First line\n"
                "    #### R-999: text of the title\n"
                "    # text as well\n"
                "- status: registered-not-ingested\n"
                "  #### R-201\n"
                "- storage_path: `raw/b.pdf`\n"
                "- status: registered-not-ingested\n",
                encoding="utf-8",
            )

            entries = parse_raw_registry_page(page)

        self.assertEqual([entry["registry_id"] for entry in entries], ["R-200", "R-201"])
        self.assertEqual(entries[0]["title"], "First line\n#### R-999: text of the title\n# text as well\n")
        self.assertEqual([entry["storage_path"] for entry in entries], ["raw/a.pdf", "raw/b.pdf"])

    def test_path_aliases_and_content_sha256_are_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                """# registry

#### R-200
- storage_path: `raw\\Folder\\Cafe\u0301.pdf`
- display_path: `raw\\Folder\\Cafe\u0301.pdf`
- path aliases:
  - `raw/Caf\u00e9.pdf`
  - `raw\\Alt\\Cafe\u0301.pdf`
- content_sha256: `ABCDEF1234`
- title: *Alias test*
- type: news-snapshot
- corpus: wiki
- target_page: `source--alias`
- status: ingested
""",
                encoding="utf-8",
            )

            entries = parse_raw_registry_page(page)

            self.assertEqual(entries[0]["storage_path"], "raw/Folder/Café.pdf")
            self.assertEqual(entries[0]["display_path"], "raw/Folder/Café.pdf")
            self.assertEqual(
                entries[0]["path_aliases"],
                ["raw/Café.pdf", "raw/Alt/Café.pdf"],
            )
            self.assertEqual(entries[0]["content_sha256"], "abcdef1234")

    def test_windows_path_alias_normalization_keeps_resolution_family_stable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            page = Path(temp_dir) / "registry.md"
            page.write_text(
                """# registry

#### R-201
- storage_path: `raw\\Folder\\Cafe\u0301.pdf`
- display_path: `raw\\Folder\\Cafe\u0301.pdf`
- path aliases:
  - `raw/Folder/Caf\u00e9.pdf`
  - `raw\\Folder\\Cafe\u0301.pdf`
- content_sha256: `ABCDEF1234`
- title: *Windows alias test*
- type: news-snapshot
- corpus: wiki
- target_page: `source--windows-alias`
- status: ingested
""",
                encoding="utf-8",
            )

            entries = parse_raw_registry_page(page)
            locators = registry_entry_locators(entries[0])
            resolution_map = build_registry_source_trace_resolution_map(entries)

            self.assertEqual(locators, ["raw/Folder/Café.pdf"])
            self.assertEqual(
                resolution_map["raw/Folder/Café.pdf"],
                ["raw/Folder/Café.pdf"],
            )
            self.assertEqual(entries[0]["content_sha256"], "abcdef1234")

    def test_export_shape_uses_summary_and_entry_pages(self) -> None:
        expected_entry_pages = live_registry_shard_pages()
        export = build_raw_registry_export(
            [
                {
                    "registry_id": "R-001",
                    "storage_path": "raw/a.pdf",
                    "display_path": "raw/a.pdf",
                    "path_aliases": ["raw/A.pdf"],
                "content_sha256": "abc123",
                "topic_family": "example-family-alpha",
                "topic_subfamily": "example-subfamily-alpha-one",
                "registered_on": "2026-04-14",
                "type": "news-snapshot",
                "corpus": "wiki",
                "target_page": "source--a",
                "status": "ingested",
                }
            ],
            "system/system-raw-registry.md",
            expected_entry_pages,
        )
        self.assertEqual(export["summary_page"], "system/system-raw-registry.md")
        self.assertEqual(export["entry_pages"], expected_entry_pages)
        self.assertEqual(export["entry_count"], 1)
        self.assertEqual(export["entries"][0]["topic_family"], "example-family-alpha")
        self.assertEqual(
            export["entries"][0]["topic_subfamily"],
            "example-subfamily-alpha-one",
        )
        self.assertEqual(export["entries"][0]["registered_on"], "2026-04-14")
        self.assertEqual(export["entries"][0]["path_aliases"], ["raw/A.pdf"])
        self.assertEqual(export["entries"][0]["content_sha256"], "abc123")

    def test_inventory_enrichment_derives_content_hash_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            payload = b"same-bytes"
            (raw_dir / "primary.pdf").write_bytes(payload)
            (raw_dir / "alias.pdf").write_bytes(payload)

            entries = [
                {
                    "registry_id": "R-300",
                    "storage_path": "raw/primary.pdf",
                    "display_path": "raw/primary.pdf",
                    "title": "Inventory enriched",
                    "type": "news-snapshot",
                    "corpus": "wiki",
                    "target_page": "source--inventory-enriched",
                    "status": "ingested",
                }
            ]

            enriched = enrich_registry_entries_with_inventory(vault, entries)

            self.assertEqual(
                enriched[0]["content_sha256"],
                hashlib.sha256(payload).hexdigest(),
            )
            self.assertEqual(enriched[0]["path_aliases"], ["raw/alias.pdf"])

    def test_inventory_enrichment_prefers_existing_raw_digest_over_stale_registry_hash(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            payload = b"current-bytes"
            (raw_dir / "current.pdf").write_bytes(payload)
            stale_digest = hashlib.sha256(b"old-bytes").hexdigest()

            entries = [
                {
                    "registry_id": "R-302",
                    "storage_path": "raw/current.pdf",
                    "display_path": "raw/current.pdf",
                    "content_sha256": stale_digest,
                    "title": "Inventory refreshed",
                    "type": "news-snapshot",
                    "corpus": "wiki",
                    "target_page": "source--inventory-refreshed",
                    "status": "ingested",
                }
            ]

            enriched = enrich_registry_entries_with_inventory(
                vault,
                entries,
                exported_enrichment={
                    ("R-302", "raw/current.pdf"): {"content_sha256": stale_digest},
                },
            )

            self.assertEqual(
                enriched[0]["content_sha256"],
                hashlib.sha256(payload).hexdigest(),
            )

    def test_inventory_enrichment_derives_infozip_c_locale_alias_from_storage_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            payload = b"same-bytes"
            storage_path = "raw/속보.pdf"
            escaped_path = infozip_c_locale_escape_path(storage_path)
            self.assertNotEqual(escaped_path, storage_path)
            (vault / escaped_path).write_bytes(payload)

            entries = [
                {
                    "registry_id": "R-301",
                    "storage_path": storage_path,
                    "display_path": storage_path,
                    "title": "Inventory enriched",
                    "type": "news-snapshot",
                    "corpus": "wiki",
                    "target_page": "source--inventory-enriched",
                    "status": "ingested",
                }
            ]

            enriched = enrich_registry_entries_with_inventory(vault, entries)

            self.assertEqual(
                enriched[0]["content_sha256"],
                hashlib.sha256(payload).hexdigest(),
            )
            self.assertEqual(enriched[0]["path_aliases"], [escaped_path])

    def test_source_trace_resolution_state_reports_invalid_export_enrichment(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            (vault / "ops" / "raw-registry.json").write_text("{broken", encoding="utf-8")

            policy, _ = load_policy(vault)
            state = load_registry_source_trace_resolution_state(vault, policy["registry_contract"])

            self.assertIn("raw/fake.pdf", state["resolution_map"])
            self.assertEqual(len(state["warnings"]), 1)
            self.assertEqual(
                state["warnings"][0]["type"],
                "raw_registry_export_enrichment_load_failed",
            )
            self.assertEqual(
                state["warnings"][0]["diagnostic_type"],
                "raw_registry_export_invalid_json",
            )

    def test_source_trace_resolution_state_reports_registry_parse_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            shard = vault / "system" / "system-raw-registry" / "wiki.md"
            shard.write_text("# bad\n\n#### R-100\noops\n", encoding="utf-8")

            policy, _ = load_policy(vault)
            state = load_registry_source_trace_resolution_state(vault, policy["registry_contract"])

            self.assertEqual(state["resolution_map"], {})
            self.assertEqual(len(state["warnings"]), 1)
            self.assertEqual(
                state["warnings"][0]["type"],
                "raw_registry_source_trace_resolution_failed",
            )
            self.assertEqual(
                state["warnings"][0]["diagnostic_type"],
                "raw_registry_invalid_continuation_line",
            )


if __name__ == "__main__":
    unittest.main()
