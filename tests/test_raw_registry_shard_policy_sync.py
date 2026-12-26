from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import pytest
import yaml

from ops.scripts.core.policy_runtime import (
    DEFAULT_POLICY_PATH,
    LOCAL_CORPUS_POLICY_PATH,
    load_policy,
    write_local_corpus_policy,
)
from ops.scripts.core.registry_exceptions_runtime import (
    RawRegistryInvalidContinuationLineError,
    RawRegistryInvalidEntryHeadingError,
)
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_runtime import load_schema, validate_with_schema
from ops.scripts.registry.raw_registry_export import (
    build_current_raw_registry_export,
    main as export_main,
    raw_registry_export_check,
)
from ops.scripts.registry.raw_registry_preflight import preflight
from ops.scripts.registry.raw_registry_runtime import (
    load_registry_source_trace_resolution_map,
)
from ops.scripts.registry.raw_registry_shard_policy_sync import (
    SCHEMA_PATH,
    build_report,
    discover_raw_registry_shards,
    main as sync_main,
    write_policy,
)
from tests.cli_test_runtime import invoke_cli_main
from tests.minimal_vault_runtime import seed_minimal_vault, set_policy_value

pytestmark = [pytest.mark.public, pytest.mark.report_contract]


def fixed_context() -> RuntimeContext:
    return RuntimeContext(
        display_timezone=dt.UTC,
        clock=lambda: dt.datetime(2026, 6, 17, 12, 0, tzinfo=dt.UTC),
    )


def _new_shard_page(
    relative_path: str = "system/system-raw-registry/wiki/new-test-shard.md",
) -> str:
    stem = Path(relative_path).stem
    link = relative_path.removeprefix("system/").removesuffix(".md")
    entry_corpus = "system" if stem.startswith("system-") else "wiki"
    return f"""---
title: "Synthetic Raw Registry Shard - {stem}"
page_type: "registry-shard"
corpus: "system"
special_role: "raw-registry-shard"
aliases:
  - "{stem}"
tags:
  - "corpus/system"
  - "type/registry-shard"
---

# {link}

## Summary
- corpus shard: `{entry_corpus}`

## Registered raw sources
- none

## Related pages
- [[system-raw-registry]]

## Source trace
- `{relative_path}`
"""


class RawRegistryShardPolicySyncTests(unittest.TestCase):
    def test_write_synchronizes_minimal_fixture_policy_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)

            public_path = vault / "ops/policies/wiki-maintainer-policy.yaml"
            original = public_path.read_bytes()
            written = write_policy(vault, "ops/policies/wiki-maintainer-policy.yaml")
            self.assertEqual(written, vault / "ops/policies/wiki-maintainer-policy.local.yaml")
            self.assertEqual(public_path.read_bytes(), original)
            report = build_report(vault, context=fixed_context())

        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["summary"]["drift_count"], 0)
        self.assertEqual(validate_with_schema(report, load_schema(SCHEMA_PATH)), [])

    def test_custom_policy_write_preserves_explicit_destination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            custom = vault / "custom-policy.yaml"
            shutil.copy2(vault / "ops/policies/wiki-maintainer-policy.yaml", custom)
            self.assertEqual(write_policy(vault, "custom-policy.yaml"), custom)
            self.assertFalse((vault / "ops/policies/wiki-maintainer-policy.local.yaml").exists())
            report = build_report(vault, policy_path="custom-policy.yaml", context=fixed_context())
            self.assertEqual(report["status"], "pass")

    def test_new_shard_without_policy_surfaces_is_reported_as_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, "ops/policies/wiki-maintainer-policy.yaml")
            shard = vault / "system" / "system-raw-registry" / "wiki" / "new-test-shard.md"
            shard.parent.mkdir(parents=True, exist_ok=True)
            shard.write_text(_new_shard_page(), encoding="utf-8")

            report = build_report(vault, context=fixed_context())

        self.assertEqual(report["status"], "fail")
        drift = report["drift"]
        self.assertIn(
            "system/system-raw-registry/wiki/new-test-shard.md",
            drift["missing_raw_registry_shard_pages"],
        )
        self.assertIn(
            "system/system-raw-registry/wiki/new-test-shard.md",
            drift["missing_raw_registry_entry_page_corpus"],
        )
        self.assertIn(
            "system/system-raw-registry/wiki/new-test-shard.md",
            drift["missing_special_required_sections"],
        )
        self.assertIn(
            "system/system-raw-registry/wiki/new-test-shard.md",
            drift["missing_frontmatter_special_pages"],
        )
        self.assertEqual(validate_with_schema(report, load_schema(SCHEMA_PATH)), [])

    def test_write_synchronizes_missing_policy_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, "ops/policies/wiki-maintainer-policy.yaml")
            shard = vault / "system" / "system-raw-registry" / "wiki" / "new-test-shard.md"
            shard.parent.mkdir(parents=True, exist_ok=True)
            shard.write_text(_new_shard_page(), encoding="utf-8")

            write_policy(vault, "ops/policies/wiki-maintainer-policy.yaml")
            report = build_report(vault, context=fixed_context())

            policy = json.loads(json.dumps(report["policy"]))

        self.assertEqual(policy["path"], "ops/policies/wiki-maintainer-policy.yaml")
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["summary"]["drift_count"], 0)
        self.assertEqual(validate_with_schema(report, load_schema(SCHEMA_PATH)), [])

    def test_a_comment_in_the_header_is_no_required_section(self) -> None:
        relative = "system/system-raw-registry/wiki/new-test-shard.md"
        page = _new_shard_page(relative)
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            shard = vault / relative
            shard.parent.mkdir(parents=True)
            shard.write_text(page.replace("---\n", "---\n## Not a section\n", 1), encoding="utf-8")

            found = discover_raw_registry_shards(vault)

        self.assertEqual(
            found[0]["required_sections"], ["Summary", "Registered raw sources", "Related pages", "Source trace"]
        )

    def test_export_rejects_omitted_nested_shards_until_policy_is_restored(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            public_path = vault / "ops/policies/wiki-maintainer-policy.yaml"
            public_bytes = public_path.read_bytes()
            initial_policy, _ = load_policy(vault)
            initial_export, destination = build_current_raw_registry_export(vault)
            export_main(["--vault", str(vault)])
            stored_bytes = destination.read_bytes()
            self.assertEqual(raw_registry_export_check(vault)["status"], "pass")

            parent = "system/system-raw-registry/wiki/example-family.md"
            child = "system/system-raw-registry/wiki/example-family-child.md"
            system = "system/system-raw-registry/system-example.md"
            pages = {
                parent: _new_shard_page(parent).replace(
                    "## Registered raw sources\n- none",
                    "## Child registry shards\n- [[system-raw-registry/wiki/example-family-child]]"
                    "\n\n## Compaction notes\n- none",
                ),
                child: _new_shard_page(child).replace(
                    "## Registered raw sources\n- none",
                    "## Registered raw sources\n#### R-101\n"
                    "- storage_path: `raw/example-child.pdf`\n"
                    "- display_path: `raw/example-child.pdf`\n"
                    "- title: *Synthetic child entry*\n"
                    "- type: news-snapshot\n- corpus: wiki\n"
                    "- target_page: `source--example-child`\n- status: registered-not-ingested",
                ),
                system: _new_shard_page(system),
            }
            for relative_path, content in pages.items():
                path = vault / relative_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            (vault / "raw/example-child.pdf").write_bytes(b"synthetic entry")
            summary = vault / "system/system-raw-registry.md"
            summary_text = summary.read_text(encoding="utf-8")
            summary.write_text(
                summary_text.replace("total registered paths: `1`", "total registered paths: `2`")
                .replace("wiki corpus entries: `1`", "wiki corpus entries: `2`")
                .replace("registered-not-ingested: `0`", "registered-not-ingested: `1`"),
                encoding="utf-8",
            )

            custom = vault / "custom-policy.yaml"
            custom.write_bytes(public_bytes)
            # Missing overlay, then a valid but stale overlay, then an explicit
            # self-contained policy. None may certify the truncated export.
            for selector, stale_overlay in ((None, False), (None, True), (str(custom), True)):
                with self.subTest(selector=selector, stale_overlay=stale_overlay):
                    if stale_overlay:
                        write_local_corpus_policy(vault, initial_policy)
                    report = raw_registry_export_check(vault, selector)
                    self.assertEqual(report["status"], "fail")
                    self.assertEqual(report["check_status"], "candidate_unavailable")
                    self.assertIn("omits 3 discovered shard page(s)", report["reason"])
                    args = ["--vault", str(vault)]
                    if selector is not None:
                        args.extend(["--policy", selector])
                    checked = invoke_cli_main(export_main, [*args, "--check"])
                    self.assertEqual(checked.exit_code, 1)
                    self.assertEqual(json.loads(checked.stdout)["check_status"], "candidate_unavailable")
                    with self.assertRaisesRegex(ValueError, "omits 3 discovered shard"):
                        export_main(args)
                    self.assertEqual(destination.read_bytes(), stored_bytes)
                    self.assertEqual(public_path.read_bytes(), public_bytes)

            # Explicit policy sync is for this newly constructed fixture, not
            # a migration from an old policy that must retain existing rules.
            write_policy(vault, "ops/policies/wiki-maintainer-policy.yaml")
            self.assertEqual(build_report(vault, context=fixed_context())["status"], "pass")
            effective, _ = load_policy(vault)
            registry = effective["registry_contract"]
            self.assertEqual(registry["raw_registry_entry_page_corpus"][parent], "wiki")
            self.assertEqual(registry["raw_registry_entry_page_corpus"][child], "wiki")
            self.assertEqual(registry["raw_registry_entry_page_corpus"][system], "system")
            self.assertEqual(
                effective["page_shape"]["special_page_required_sections"][parent],
                ["Summary", "Child registry shards", "Compaction notes", "Related pages", "Source trace"],
            )
            export_main(["--vault", str(vault)])
            exported = json.loads(destination.read_bytes())
            self.assertEqual(
                set(exported["entry_pages"]),
                set(initial_export["entry_pages"]) | set(pages),
            )
            self.assertEqual(exported["entry_count"], initial_export["entry_count"] + 1)
            self.assertEqual(
                {entry["registry_id"] for entry in exported["entries"]},
                {entry["registry_id"] for entry in initial_export["entries"]} | {"R-101"},
            )
            self.assertEqual(raw_registry_export_check(vault)["status"], "pass")
            inventory = preflight(vault, context=fixed_context())
            self.assertEqual(inventory["status"], "pass")
            self.assertEqual(inventory["stats"]["entry_count"], exported["entry_count"])
            resolved = load_registry_source_trace_resolution_map(vault, registry)
            self.assertEqual(resolved["raw/example-child.pdf"], ["raw/example-child.pdf"])
            self.assertEqual(public_path.read_bytes(), public_bytes)
            self.assertEqual(custom.read_bytes(), public_bytes)

    def test_export_retains_known_shard_when_overlay_and_role_are_lost(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            relative = "system/system-raw-registry/wiki/example-retirement.md"
            shard = vault / relative
            entry = (
                "#### R-101\n"
                "- storage_path: `raw/example-retirement.pdf`\n"
                "- display_path: `raw/example-retirement.pdf`\n"
                "- title: *Synthetic entry*\n"
                "- type: news-snapshot\n- corpus: wiki\n"
                "- target_page: `source--example-retirement`\n- status: registered-not-ingested"
            )
            original = _new_shard_page(relative).replace(
                "## Registered raw sources\n- none", f"## Registered raw sources\n{entry}",
            )
            shard.parent.mkdir(parents=True, exist_ok=True)
            shard.write_text(original, encoding="utf-8")
            (vault / "raw/example-retirement.pdf").write_bytes(b"synthetic entry")
            overlay = write_policy(vault, DEFAULT_POLICY_PATH)
            overlay_bytes = overlay.read_bytes()

            destinations = [
                ([], vault / "ops/raw-registry.json"),
                (["--out", "generated/registry/export.json"], vault / "generated/registry/export.json"),
            ]
            args = ["--vault", str(vault)]
            for flags, _ in destinations:
                export_main([*args, *flags])
            stored = {path: path.read_bytes() for _, path in destinations}
            for content in stored.values():
                exported = json.loads(content)
                self.assertEqual(exported["entry_count"], 2)
                self.assertIn(relative, exported["entry_pages"])

            overlay.unlink()
            without_role = original.replace('special_role: "raw-registry-shard"\n', "")
            without_markers = without_role.replace('page_type: "registry-shard"\n', "")
            for label, content in (("role", without_role), ("both markers", without_markers)):
                shard.write_text(content, encoding="utf-8")
                for flags, path in destinations:
                    with self.subTest(missing=label, destination=path.name):
                        with self.assertRaisesRegex(ValueError, "previously exported shard"):
                            export_main([*args, *flags])
                        self.assertEqual(path.read_bytes(), stored[path])
                        checked = invoke_cli_main(export_main, [*args, *flags, "--check"])
                        self.assertEqual(checked.exit_code, 1)
                        report = json.loads(checked.stdout)
                        self.assertEqual(report["check_status"], "candidate_unavailable")
                        self.assertIn(relative, report["reason"])
                        self.assertEqual(path.read_bytes(), stored[path])

            # Losing the shard file as well must not erase its registrations.
            shard.unlink()
            for flags, path in destinations:
                with self.subTest(missing="shard file", destination=path.name):
                    with self.assertRaisesRegex(ValueError, "omits previously exported registry IDs: R-101"):
                        export_main([*args, *flags])
                    self.assertEqual(path.read_bytes(), stored[path])
                    checked = invoke_cli_main(export_main, [*args, *flags, "--check"])
                    self.assertEqual(checked.exit_code, 1)
                    report = json.loads(checked.stdout)
                    self.assertEqual(report["check_status"], "candidate_unavailable")
                    self.assertIn("R-101", report["reason"])
                    self.assertEqual(path.read_bytes(), stored[path])
                    self.assertEqual((vault / "raw/example-retirement.pdf").read_bytes(), b"synthetic entry")

            # Even without a prior export, the remaining page type identifies
            # a malformed shard. Sync must not silently discard its policy.
            shard.write_text(without_role, encoding="utf-8")
            fresh = vault / "generated/registry/fresh.json"
            with self.assertRaisesRegex(ValueError, "invalid special_role"):
                export_main([*args, "--out", str(fresh)])
            self.assertFalse(fresh.exists())
            with self.assertRaisesRegex(ValueError, "invalid special_role"):
                write_policy(vault, DEFAULT_POLICY_PATH)
            self.assertFalse((vault / LOCAL_CORPUS_POLICY_PATH).exists())

            # Restoring the original metadata and effective policy restores
            # the match without having to regenerate the retained export.
            shard.write_text(original, encoding="utf-8")
            overlay.write_bytes(overlay_bytes)
            for flags, path in destinations:
                checked = invoke_cli_main(export_main, [*args, *flags, "--check"])
                self.assertEqual(checked.exit_code, 0)
                self.assertEqual(json.loads(checked.stdout)["check_status"], "match")
                self.assertEqual(path.read_bytes(), stored[path])

            # Model an intentional retirement by moving the registration into
            # an active shard, removing the old page and synchronizing policy.
            root_shard = vault / "system/system-raw-registry/wiki.md"
            root_text = root_shard.read_text(encoding="utf-8")
            root_shard.write_text(
                root_text.replace("\n## Related pages\n", f"\n{entry}\n\n## Related pages\n"),
                encoding="utf-8",
            )
            shard.unlink()
            write_policy(vault, DEFAULT_POLICY_PATH)
            for flags, path in destinations:
                checked = invoke_cli_main(export_main, [*args, *flags, "--check"])
                self.assertEqual(checked.exit_code, 1)
                self.assertEqual(json.loads(checked.stdout)["check_status"], "mismatch")
                self.assertEqual(path.read_bytes(), stored[path])
                export_main([*args, *flags])
                exported = json.loads(path.read_bytes())
                self.assertEqual(exported["entry_count"], 2)
                self.assertNotIn(relative, exported["entry_pages"])
                self.assertEqual(
                    {item["registry_id"] for item in exported["entries"]}, {"R-100", "R-101"},
                )
                checked = invoke_cli_main(export_main, [*args, *flags, "--check"])
                self.assertEqual(checked.exit_code, 0)

    def test_export_rejects_entry_heading_with_extra_text_instead_of_dropping_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            relative = "system/system-raw-registry/wiki/new-test-shard.md"
            entry = (
                "#### R-201: Synthetic title\n"
                "- storage_path: `raw/new-test-entry.pdf`\n"
                "- display_path: `raw/new-test-entry.pdf`\n"
                "- title: *Synthetic entry*\n"
                "- type: news-snapshot\n- corpus: wiki\n"
                "- target_page: `source--new-test-entry`\n- status: registered-not-ingested"
            )
            shard = vault / relative
            shard.parent.mkdir(parents=True, exist_ok=True)
            shard.write_text(
                _new_shard_page(relative).replace(
                    "## Registered raw sources\n- none", f"## Registered raw sources\n{entry}",
                ),
                encoding="utf-8",
            )
            (vault / "raw/new-test-entry.pdf").write_bytes(b"synthetic entry")
            write_policy(vault, DEFAULT_POLICY_PATH)

            # Before this guard the export succeeded with R-100 only.
            args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
            destination = vault / "generated/registry/export.json"
            with self.assertRaises(RawRegistryInvalidEntryHeadingError) as ctx:
                export_main(args)
            self.assertEqual(ctx.exception.line, "#### R-201: Synthetic title")
            self.assertFalse(destination.exists())
            checked = invoke_cli_main(export_main, [*args, "--check"])
            self.assertEqual(checked.exit_code, 1)
            report = json.loads(checked.stdout)
            self.assertEqual(report["check_status"], "candidate_unavailable")
            self.assertIn("R-201: Synthetic title", report["reason"])

    def test_export_rejects_indented_heading_text_instead_of_rewriting_the_entry_above(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            relative = "system/system-raw-registry/wiki/new-test-shard.md"

            def entry(heading: str, name: str) -> str:
                return (
                    f"{heading}\n"
                    f"- storage_path: `raw/{name}.pdf`\n"
                    f"- display_path: `raw/{name}.pdf`\n"
                    f"- title: *Synthetic entry {name}*\n"
                    "- type: news-snapshot\n- corpus: wiki\n"
                    f"- target_page: `source--{name}`\n- status: registered-not-ingested\n"
                )

            def write_shard(body: str) -> None:
                shard = vault / relative
                shard.parent.mkdir(parents=True, exist_ok=True)
                shard.write_text(
                    _new_shard_page(relative).replace(
                        "## Registered raw sources\n- none", f"## Registered raw sources\n{body}",
                    ),
                    encoding="utf-8",
                )

            for name in ("old", "new"):
                (vault / f"raw/{name}.pdf").write_bytes(name.encode())
            write_shard(entry("#### R-300", "old"))
            write_policy(vault, DEFAULT_POLICY_PATH)
            args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
            destination = vault / "generated/registry/export.json"
            export_main(args)
            exported = destination.read_bytes()
            self.assertIn(b"raw/old.pdf", exported)

            # Before this guard the export succeeded, R-300 pointed at
            # raw/new.pdf, R-301 was absent, and the check passed.
            block_string = "- path_aliases: |\n    raw/old-alias.pdf\n"
            shards = {
                "after a field": entry("#### R-300", "old") + entry("  #### R-301: new item", "new"),
                "after a block string, with a comment under it": (
                    entry("#### R-300", "old")
                    + block_string
                    + entry("  #### R-301: new item\n    # editor note", "new")
                ),
            }
            for label, body in shards.items():
                with self.subTest(shard=label):
                    write_shard(body)
                    with self.assertRaises(RawRegistryInvalidContinuationLineError) as ctx:
                        export_main(args)
                    self.assertEqual(ctx.exception.registry_id, "R-300")
                    self.assertEqual(ctx.exception.line, "  #### R-301: new item")
                    self.assertEqual(destination.read_bytes(), exported)
                    checked = invoke_cli_main(export_main, [*args, "--check"])
                    self.assertEqual(checked.exit_code, 1)
                    report = json.loads(checked.stdout)
                    self.assertEqual(report["check_status"], "candidate_unavailable")
                    self.assertIn("R-301: new item", report["reason"])
                    self.assertEqual(destination.read_bytes(), exported)

    def test_unreadable_shard_with_entries_is_rejected_instead_of_skipped(self) -> None:
        relative = "system/system-raw-registry/wiki/new-test-shard.md"
        entry = (
            "#### R-201\n"
            "- storage_path: `raw/new-test-entry.pdf`\n"
            "- display_path: `raw/new-test-entry.pdf`\n"
            "- title: *Synthetic entry*\n"
            "- type: news-snapshot\n- corpus: wiki\n"
            "- target_page: `source--new-test-entry`\n- status: registered-not-ingested"
        )
        page = _new_shard_page(relative).replace(
            "## Registered raw sources\n- none", f"## Registered raw sources\n{entry}",
        )
        without_markers = page.replace('special_role: "raw-registry-shard"\n', "").replace(
            'page_type: "registry-shard"\n', "",
        )
        cases = {
            "byte order mark": ("\ufeff" + page, "byte order mark"),
            "leading blank line": ("\n" + page, "not a readable shard"),
            "no shard markers": (without_markers, "not a readable shard"),
        }
        for label, (content, message) in cases.items():
            with self.subTest(shard=label), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                overlay = write_policy(vault, DEFAULT_POLICY_PATH)
                overlay_bytes = overlay.read_bytes()
                shard = vault / relative
                shard.parent.mkdir(parents=True, exist_ok=True)
                shard.write_text(content, encoding="utf-8")
                (vault / "raw/new-test-entry.pdf").write_bytes(b"synthetic entry")

                # Before this guard the file was skipped: sync passed, export
                # passed, and R-201 was missing from both without a diagnostic.
                with self.assertRaisesRegex(ValueError, message) as ctx:
                    build_report(vault, context=fixed_context())
                self.assertIn(relative, str(ctx.exception))
                with self.assertRaisesRegex(ValueError, message):
                    write_policy(vault, DEFAULT_POLICY_PATH)
                self.assertEqual(overlay.read_bytes(), overlay_bytes)

                args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
                destination = vault / "generated/registry/export.json"
                with self.assertRaisesRegex(ValueError, message):
                    export_main(args)
                self.assertFalse(destination.exists())
                checked = invoke_cli_main(export_main, [*args, "--check"])
                self.assertEqual(checked.exit_code, 1)
                report = json.loads(checked.stdout)
                self.assertEqual(report["check_status"], "candidate_unavailable")
                self.assertIn(relative, report["reason"])

    def test_shard_behind_unseen_characters_is_rejected_whatever_its_entries_look_like(self) -> None:
        relative = "system/system-raw-registry/wiki/new-test-shard.md"
        empty = _new_shard_page(relative)
        # The heading carries extra text, so the entry scan does not know it.
        page = empty.replace(
            "## Registered raw sources\n- none",
            "## Registered raw sources\n#### R-201: new item\n"
            "- storage_path: `raw/new-test-entry.pdf`\n"
            "- display_path: `raw/new-test-entry.pdf`\n"
            "- title: *Synthetic entry*\n"
            "- type: news-snapshot\n- corpus: wiki\n"
            "- target_page: `source--new-test-entry`\n- status: registered-not-ingested",
        )
        self.assertNotEqual(page, empty)
        cases = {
            "byte order mark": ("\ufeff" + page, "byte order mark"),
            "blank line": ("\n" + page, "has shard frontmatter"),
            "line of no-break space": ("\u00a0\n" + page, "has shard frontmatter"),
            "zero-width space before the delimiter": ("\u200b" + page, "has shard frontmatter"),
            "zero-width space after the delimiter": (
                page.replace("---\n", "---\u200b\n", 1),
                "has shard frontmatter",
            ),
            "zero-width space inside the delimiter": (
                page.replace("---\n", "-\u200b--\n", 1),
                "has shard frontmatter",
            ),
            "indented delimiter": ("    " + page, "has shard frontmatter"),
            "indented delimiter, another role inside a field": (
                "  " + page.replace("\n---\n\n# ", '\nexample:\n  special_role: "note"\n  page_type: "note"\n---\n\n# ', 1),
                "has shard frontmatter",
            ),
            "indented header": (
                "".join(f"\t{line}\n" for line in page.split("\n\n# ")[0].splitlines()) + page.split("\n---\n")[1],
                "has shard frontmatter",
            ),
            "block not closed": (page.replace("\n---\n\n# ", "\n\n# ", 1), "frontmatter that cannot be read"),
            "byte order mark, no entries": ("\ufeff" + empty, "has shard frontmatter"),
            "byte order mark, block not closed": (
                "\ufeff" + page.replace("\n---\n\n# ", "\n\n# ", 1),
                "frontmatter that cannot be read",
            ),
            "byte order mark, block not closed, quoted keys": (
                "\ufeff"
                + page.replace("page_type:", '"page_type":')
                .replace("special_role:", '"special_role":')
                .replace("\n---\n\n# ", "\n\n# ", 1),
                "frontmatter that cannot be read",
            ),
            "byte order mark, block not closed, blank line above the role keys": (
                "\ufeff" + page.replace("\npage_type:", "\n\npage_type:").replace("\n---\n\n# ", "\n\n# ", 1),
                "frontmatter that cannot be read",
            ),
        }
        for label, (content, message) in cases.items():
            with self.subTest(shard=label), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                overlay = write_policy(vault, DEFAULT_POLICY_PATH)
                overlay_bytes = overlay.read_bytes()
                shard = vault / relative
                shard.parent.mkdir(parents=True, exist_ok=True)
                shard.write_text(content, encoding="utf-8")
                (vault / "raw/new-test-entry.pdf").write_bytes(b"synthetic entry")

                # Before this guard the file was left out: sync passed, export
                # passed, the check matched, and R-201 was in none of them.
                with self.assertRaisesRegex(ValueError, message) as ctx:
                    build_report(vault, context=fixed_context())
                self.assertIn("not a readable shard", str(ctx.exception))
                self.assertIn(relative, str(ctx.exception))
                with self.assertRaisesRegex(ValueError, message):
                    write_policy(vault, DEFAULT_POLICY_PATH)
                self.assertEqual(overlay.read_bytes(), overlay_bytes)

                args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
                destination = vault / "generated/registry/export.json"
                with self.assertRaisesRegex(ValueError, message):
                    export_main(args)
                self.assertFalse(destination.exists())
                checked = invoke_cli_main(export_main, [*args, "--check"])
                self.assertEqual(checked.exit_code, 1)
                report = json.loads(checked.stdout)
                self.assertEqual(report["check_status"], "candidate_unavailable")
                self.assertIn(relative, report["reason"])

    def test_hidden_frontmatter_that_cannot_be_read_is_refused_whatever_its_lines_say(self) -> None:
        relative = "system/system-raw-registry/wiki/new-test-shard.md"
        # The heading carries extra text, so the entry scan does not know it.
        page = _new_shard_page(relative).replace(
            "## Registered raw sources\n- none",
            "## Registered raw sources\n#### R-201: new item\n- storage_path: `raw/new-test-entry.pdf`",
        )
        header = "\n".join(page.split("\n---\n")[0].splitlines()[1:])
        rest = page.split("\n---\n", 1)[1]
        quoted = header.replace("page_type:", '"page_type":').replace("special_role:", '"special_role":')
        body = "\n# working note\n\n- plain text\n"
        example = "\n```yaml\npage_type: registry-shard\nspecial_role: raw-registry-shard\n```\n"
        # Damaged shards and notes that open with a Markdown rule. No rule over
        # the text of a block that is not read tells the two apart: each one
        # that was tried took a file of one group for the other.
        unreadable = {
            "shard, block not closed, quoted keys": f"\ufeff---\n{quoted}\n{rest}",
            "shard, block not closed, quoted keys, under a blank line": f"\n---\n{quoted}\n{rest}",
            "shard, block not closed, blank line above the role keys": (
                "\ufeff---\n" + header.replace("\npage_type:", "\n\npage_type:") + f"\n{rest}"
            ),
            "shard, block not closed, comment above the role keys": f"\ufeff---\n# raw registry shard\n{header}\n{rest}",
            "shard, closed block with a line that YAML cannot read": (
                "\ufeff---\n" + quoted.replace('corpus: "system"', 'corpus: "system') + f"\n---\n{rest}"
            ),
            # YAML takes no tab for indentation, so what stands behind one is not known.
            "shard, role keys behind a tab": (
                f"\ufeff---\ntitle: A\nroles:\n\tpage_type: registry-shard\n\tspecial_role: raw-registry-shard\n---\n{rest}"
            ),
            "note, code example with a tab in front of a key": (
                f"\t---\n\tparent:\n\t\tchild: Example\n\t---\n\n{body}"
            ),
            "note, one rule": f"\n---\n{body}",
            "note, rules around text": f"\ufeff---\ntext\n---\n{body}",
            "note, rules around text, YAML example in the body": f"\n---\ntext\n---\n{body}{example}",
            "note, rule, heading, YAML example, later rule": f"\n---\n# Working note\n{example}\n---\n{body}",
            "note, rules around an example line outside a code block": (
                f"\n---\nShard header fields (for reference)\n\npage_type: registry-shard\n\n---\n{body}"
            ),
        }
        # Files the frontmatter parser does read, or that open with no delimiter.
        notes = {
            "rule, heading, later rule: an empty block": f"\n---\n# Working note\n---\n{body}{example}",
            "note frontmatter behind a byte order mark, YAML example in the body": (
                f'\ufeff---\ntitle: "Working note"\n---\n{body}{example}'
            ),
            "text above the rules, YAML example between them": f"Working note\n\n---\n{example}\n---\n{body}",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, DEFAULT_POLICY_PATH)
            target = vault / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            for label, content in unreadable.items():
                with self.subTest(file=label):
                    target.write_text(content, encoding="utf-8")

                    with self.assertRaisesRegex(ValueError, "frontmatter that cannot be read") as ctx:
                        build_report(vault, context=fixed_context())
                    self.assertIn(relative, str(ctx.exception))

                    # Without the characters above its delimiter the frontmatter
                    # parser refuses the same file itself.
                    target.write_text(content.lstrip("\ufeff\n"), encoding="utf-8")
                    with self.assertRaises((ValueError, yaml.YAMLError)):
                        build_report(vault, context=fixed_context())

            for label, content in notes.items():
                with self.subTest(note=label):
                    target.write_text(content, encoding="utf-8")

                    report = build_report(vault, context=fixed_context())

                    self.assertEqual(report["status"], "pass")
                    self.assertEqual(report["summary"]["drift_count"], 0)

            # A refused note stops the commands by name and nothing is written.
            # With text above the dashes it is a note again.
            refused = unreadable["note, rule, heading, YAML example, later rule"]
            target.write_text(refused, encoding="utf-8")
            args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
            destination = vault / "generated/registry/export.json"
            with self.assertRaisesRegex(ValueError, "put text above the dashes"):
                export_main(args)
            self.assertFalse(destination.exists())
            checked = invoke_cli_main(export_main, [*args, "--check"])
            self.assertEqual(checked.exit_code, 1)
            report = json.loads(checked.stdout)
            self.assertEqual(report["check_status"], "candidate_unavailable")
            self.assertIn(relative, report["reason"])

            target.write_text(f"Working note\n{refused}", encoding="utf-8")
            export_main(args)
            checked = invoke_cli_main(export_main, [*args, "--check"])
            self.assertEqual(checked.exit_code, 0)
            self.assertEqual(json.loads(checked.stdout)["check_status"], "match")

    def test_notes_without_entries_under_the_shard_root_are_still_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, DEFAULT_POLICY_PATH)
            note = vault / "system/system-raw-registry/wiki/working-note.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            body = "# working note\n\n#### Not a registry ID\n- plain text\n"
            notes = {
                "no frontmatter": body,
                "note frontmatter behind a byte order mark": (
                    f'\ufeff---\ntitle: "Working note"\npage_type: "note"\n---\n\n{body}'
                ),
                "text above a shard header": f"draft\n{_new_shard_page(note.relative_to(vault).as_posix())}{body}",
                # Its closing dashes stand as far in as its opening ones.
                "code example": f"    ---\n    title: Example\n    ---\n\n{body}",
                "code example under a blank line": f"\n    ---\n    title: Example\n    ---\n\n{body}",
                "code example with tabs": f"\t---\n\ttitle: Example\n\t---\n\n{body}",
                "code example with tabs and spaces": f"\t---\n    title: Example\n  \t---\n\n{body}",
                "code example with a shard header inside a field": (
                    "    ---\n    example:\n      special_role: raw-registry-shard\n    text: |\n"
                    f"      page_type: registry-shard\n    ---\n\n{body}"
                ),
                "code example with dashes in a value": (
                    f"    ---\n    title: |\n      ---\n    page: Example\n    ---\n\n{body}"
                ),
            }
            for label, content in notes.items():
                with self.subTest(note=label):
                    note.write_text(content, encoding="utf-8")

                    report = build_report(vault, context=fixed_context())

                    self.assertEqual(report["status"], "pass")
                    self.assertEqual(report["summary"]["drift_count"], 0)

    def test_note_that_opens_with_a_markdown_rule_does_not_stop_sync_or_export(self) -> None:
        body = "\n# working note\n\n#### Not a registry ID\n- plain text\n"
        entry = "#### K-9\n- storage_path: `raw/new-test-entry.pdf`\n- status: registered-not-ingested\n"
        notes = {
            # Spacing between the dashes is not spacing around a delimiter.
            "rule with spaces": f"- - -\n{body}",
            "rule with spaces under a blank line": f"\n- - -\n{body}",
            "rule with spaces behind a byte order mark": f"\ufeff- - -\n{body}",
            "rules with spaces around text": f"- - -\ntext\n- - -\n{body}",
            "rule with tabs": f"-\t-\t-\n{body}",
            "rule with no-break spaces": f"-\u00a0-\u00a0-\n{body}",
            # Dashes under a first line of text open nothing.
            "rule of dashes under a line of text": f"Working note\n\n---\n{body}",
            "rules of dashes around text under a line of text": f"Working note\n\n---\ntext\n---\n{body}",
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            overlay = write_policy(vault, DEFAULT_POLICY_PATH)
            overlay_bytes = overlay.read_bytes()
            note = vault / "system/system-raw-registry/wiki/working-note.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            for label, content in notes.items():
                with self.subTest(note=label):
                    note.write_text(content, encoding="utf-8")
                    report = build_report(vault, context=fixed_context())
                    self.assertEqual(report["status"], "pass")
                    self.assertEqual(report["summary"]["drift_count"], 0)

                    # An entry under the rule is still not passed over.
                    note.write_text(f"{content}\n{entry}", encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "holds registry entries"):
                        build_report(vault, context=fixed_context())

            # With such a note in place the three commands run through.
            note.write_text(notes["rule with spaces"], encoding="utf-8")
            write_policy(vault, DEFAULT_POLICY_PATH)
            self.assertEqual(overlay.read_bytes(), overlay_bytes)
            args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
            export_main(args)
            checked = invoke_cli_main(export_main, [*args, "--check"])
            self.assertEqual(checked.exit_code, 0)
            self.assertEqual(json.loads(checked.stdout)["check_status"], "match")

    def test_frontmatter_comment_in_a_note_is_not_a_registry_entry(self) -> None:
        frontmatter = '---\ntitle: "Working note"\n#### K-9\npage_type: "note"\n---\n'
        entry = "#### K-9\n- storage_path: `raw/new-test-entry.pdf`\n- status: registered-not-ingested\n"
        # The same header behind characters that show nothing is the header of
        # the same note: its comment is no entry there either.
        headers = {
            "read as it stands": frontmatter,
            "behind a byte order mark": f"\ufeff{frontmatter}",
            "under a blank line": f"\n{frontmatter}",
            "under a line of no-break space": f"\u00a0\n{frontmatter}",
            "zero-width space after the delimiter": frontmatter.replace("---\n", "---\u200b\n", 1),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, DEFAULT_POLICY_PATH)
            note = vault / "system/system-raw-registry/wiki/working-note.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            for label, header in headers.items():
                with self.subTest(header=label):
                    note.write_text(f"{header}\n# working note\n- plain text\n", encoding="utf-8")

                    report = build_report(vault, context=fixed_context())

                    self.assertEqual(report["status"], "pass")
                    self.assertEqual(report["summary"]["drift_count"], 0)

                    # The same note with an entry in its body is still
                    # rejected, also right under the header.
                    for body in (f"\n# working note\n\n{entry}", entry):
                        note.write_text(f"{header}{body}", encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "holds registry entries"):
                            build_report(vault, context=fixed_context())

    def test_frontmatter_comment_under_an_indented_first_key_is_not_a_registry_entry(self) -> None:
        # Discovery reads this header as a mapping, so the entry scan has to
        # leave the same lines out.
        frontmatter = '---\n  title: "Working note"\n#### K-9\npage_type: "note"\n---\n'
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            write_policy(vault, DEFAULT_POLICY_PATH)
            note = vault / "system/system-raw-registry/wiki/working-note.md"
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(f"{frontmatter}\n# working note\n- plain text\n", encoding="utf-8")

            report = build_report(vault, context=fixed_context())

        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["summary"]["drift_count"], 0)

    def test_export_retirement_requires_exact_ids_and_prior_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            args = ["--vault", str(vault)]
            _, destination = build_current_raw_registry_export(vault)
            export_main(args)
            stored = destination.read_bytes()
            digest = hashlib.sha256(stored).hexdigest()

            # Same entry count is not evidence that a registration survived.
            root_shard = vault / "system/system-raw-registry/wiki.md"
            original = root_shard.read_text(encoding="utf-8")
            root_shard.write_text(original.replace("#### R-100", "#### R-102"), encoding="utf-8")
            attempts = (
                ([], "omits previously exported registry IDs: R-100"),
                (["--retire-registry-id", "R-100"], "matching previous export SHA-256"),
                (["--previous-export-sha256", digest], "requires exact IDs"),
                (["--retire-registry-id", "R-100", "--previous-export-sha256", "0" * 64], "matching previous"),
                (["--retire-registry-id", "R-102", "--previous-export-sha256", digest], "exactly match"),
                (["--retire-registry-id", "R-100", "--retire-registry-id", "R-102",
                  "--previous-export-sha256", digest], "exactly match"),
                (["--retire-registry-id", "R-100", "--retire-registry-id", "R-100",
                  "--previous-export-sha256", digest], "exactly match"),
            )
            for flags, message in attempts:
                with self.subTest(flags=flags):
                    with self.assertRaisesRegex(ValueError, message):
                        export_main([*args, *flags])
                    self.assertEqual(destination.read_bytes(), stored)

            checked = invoke_cli_main(export_main, [*args, "--check"])
            self.assertEqual(checked.exit_code, 1)
            self.assertEqual(json.loads(checked.stdout)["check_status"], "candidate_unavailable")
            approval = ["--retire-registry-id", "R-100", "--previous-export-sha256", digest]
            checked = invoke_cli_main(export_main, [*args, *approval, "--check"])
            self.assertEqual(checked.exit_code, 2)
            self.assertEqual(destination.read_bytes(), stored)

            fresh = vault / "generated/fresh.json"
            with self.assertRaisesRegex(ValueError, "requires an existing valid export"):
                export_main([*args, *approval, "--out", str(fresh)])
            self.assertFalse(fresh.exists())
            export_main([*args, *approval])
            exported = json.loads(destination.read_bytes())
            self.assertEqual(exported["entry_count"], 1)
            self.assertEqual({entry["registry_id"] for entry in exported["entries"]}, {"R-102"})
            self.assertEqual(raw_registry_export_check(vault)["check_status"], "match")
            self.assertTrue((vault / "raw/fake.pdf").is_file())
            new_bytes = destination.read_bytes()
            with self.assertRaisesRegex(ValueError, "matching previous export SHA-256"):
                export_main([*args, *approval])
            self.assertEqual(destination.read_bytes(), new_bytes)

    def test_export_rejects_a_repeated_field_instead_of_exporting_its_last_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            relative = "system/system-raw-registry/wiki/new-test-shard.md"

            def entry(heading: str, name: str) -> str:
                return (
                    f"{heading}\n"
                    f"- storage_path: `raw/{name}.pdf`\n"
                    f"- display_path: `raw/{name}.pdf`\n"
                    f"- title: *Synthetic entry {name}*\n"
                    "- type: news-snapshot\n- corpus: wiki\n"
                    f"- target_page: `source--{name}`\n- status: registered-not-ingested\n"
                )

            def write_shard(body: str) -> None:
                shard = vault / relative
                shard.parent.mkdir(parents=True, exist_ok=True)
                shard.write_text(
                    _new_shard_page(relative).replace(
                        "## Registered raw sources\n- none", f"## Registered raw sources\n{body}",
                    ),
                    encoding="utf-8",
                )

            for name in ("old", "new"):
                (vault / f"raw/{name}.pdf").write_bytes(name.encode())
            write_shard(entry("#### R-300", "old"))
            write_policy(vault, DEFAULT_POLICY_PATH)
            args = ["--vault", str(vault), "--out", "generated/registry/export.json"]
            destination = vault / "generated/registry/export.json"
            export_main(args)
            exported = destination.read_bytes()
            self.assertIn(b"raw/old.pdf", exported)

            # Before this guard the export succeeded with R-300 pointing at
            # raw/new.pdf, the second shard without R-301, and the check passed.
            shards = {
                "one field again": entry("#### R-300", "old") + "- storage_path: `raw/new.pdf`\n",
                "a second entry's fields under an indented heading line": (
                    entry("#### R-300", "old") + entry("  ### R-301: new item", "new")
                ),
            }
            for label, body in shards.items():
                with self.subTest(shard=label):
                    write_shard(body)
                    with self.assertRaisesRegex(ValueError, "R-300 gives a field more than once: .*storage_path"):
                        export_main(args)
                    self.assertEqual(destination.read_bytes(), exported)
                    checked = invoke_cli_main(export_main, [*args, "--check"])
                    self.assertEqual(checked.exit_code, 1)
                    report = json.loads(checked.stdout)
                    self.assertEqual(report["check_status"], "candidate_unavailable")
                    self.assertIn("storage_path", report["reason"])
                    self.assertEqual(destination.read_bytes(), exported)

    def test_export_preserves_unusable_previous_history(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            args = ["--vault", str(vault)]
            initial, destination = build_current_raw_registry_export(vault)
            export_main(args)
            invalid_exports = (
                b"{",
                json.dumps({**initial, "entry_pages": None}).encode("utf-8"),
                json.dumps({**initial, "entries": []}).encode("utf-8"),
                json.dumps({**initial, "entries": [{}]}).encode("utf-8"),
                json.dumps({**initial, "entry_count": True}).encode("utf-8"),
                json.dumps({
                    **initial, "entry_count": 2, "entries": initial["entries"] * 2,
                }).encode("utf-8"),
            )
            for stored in invalid_exports:
                with self.subTest(stored=stored):
                    destination.write_bytes(stored)
                    with self.assertRaises(ValueError):
                        export_main(args)
                    self.assertEqual(destination.read_bytes(), stored)
                    self.assertEqual(
                        raw_registry_export_check(vault)["check_status"], "candidate_unavailable",
                    )
                    self.assertEqual(destination.read_bytes(), stored)

    def test_export_check_rejects_report_paths_aliasing_selected_export(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir).resolve()
            seed_minimal_vault(vault)
            base_policy = vault / DEFAULT_POLICY_PATH
            original_policy = base_policy.read_bytes()
            set_policy_value(vault, ("registry_contract", "raw_registry_export"), "generated/policy.json")
            custom_policy = base_policy.with_name("custom-registry.yaml")
            shutil.copyfile(base_policy, custom_policy)
            base_policy.write_bytes(original_policy)

            for flags in (
                [],
                ["--out", "generated\\custom.json"],
                ["--policy", str(custom_policy)],
            ):
                with self.subTest(flags=flags):
                    args = ["--vault", str(vault), *flags]
                    export_main(args)
                    policy_path = str(custom_policy) if "--policy" in flags else None
                    explicit_out = flags[1] if "--out" in flags else None
                    _, destination = build_current_raw_registry_export(
                        vault, policy_path, out_path=explicit_out,
                    )
                    stored = destination.read_bytes()
                    relative = destination.relative_to(vault)
                    for alias in (
                        relative.as_posix(),
                        str(destination),
                        (relative.parent / ".." / relative.parent.name / relative.name).as_posix(),
                    ):
                        with self.subTest(alias=alias):
                            checked = invoke_cli_main(
                                export_main, [*args, "--check", "--check-out", alias],
                            )
                            self.assertEqual(checked.exit_code, 2)
                            self.assertIn("--check-out must not refer", checked.stderr)
                            self.assertEqual(checked.stdout, "")
                            self.assertEqual(destination.read_bytes(), stored)
                    checked = invoke_cli_main(export_main, [*args, "--check"])
                    self.assertEqual(checked.exit_code, 0)
                    self.assertEqual(json.loads(checked.stdout)["check_status"], "match")

    def test_export_check_rejects_report_file_and_directory_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir).resolve()
            seed_minimal_vault(vault)
            args = ["--vault", str(vault)]
            export_main(args)
            _, destination = build_current_raw_registry_export(vault)
            stored = destination.read_bytes()

            for kind in ("hardlink", "symlink", "directory symlink"):
                with self.subTest(kind=kind):
                    link = vault / kind.replace(" ", "-")
                    try:
                        if kind == "hardlink":
                            link.hardlink_to(destination)
                            alias = link
                        elif kind == "symlink":
                            link.symlink_to(destination)
                            alias = link
                        else:
                            link.symlink_to(destination.parent, target_is_directory=True)
                            alias = link / destination.name
                    except (NotImplementedError, OSError):
                        self.skipTest(f"{kind} creation is unavailable in this environment")
                    checked = invoke_cli_main(
                        export_main, [*args, "--check", "--check-out", str(alias)],
                    )
                    self.assertEqual(checked.exit_code, 2)
                    self.assertIn("--check-out must not refer", checked.stderr)
                    self.assertEqual(destination.read_bytes(), stored)
                    self.assertTrue(alias.samefile(destination))

    def test_export_check_preserves_failed_and_missing_exports_and_separate_reports(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir).resolve() / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            args = ["--vault", str(vault)]
            export_main(args)
            _, destination = build_current_raw_registry_export(vault)
            stored = destination.read_bytes()
            relative = destination.relative_to(vault).as_posix()
            report_path = Path(temp_dir).resolve() / "check.json"

            for content, expected_status, exit_code in (
                (stored, "match", 0),
                (stored + b"\n", "format_mismatch", 1),
                (b"{", "candidate_unavailable", 1),
                (None, "missing", 1),
            ):
                with self.subTest(status=expected_status):
                    if content is None:
                        destination.unlink()
                    else:
                        destination.write_bytes(content)
                    checked = invoke_cli_main(
                        export_main, [*args, "--check", "--check-out", relative],
                    )
                    self.assertEqual(checked.exit_code, 2)
                    self.assertIn("--check-out must not refer", checked.stderr)
                    checked = invoke_cli_main(
                        export_main, [*args, "--check", "--check-out", str(report_path)],
                    )
                    self.assertEqual(checked.exit_code, exit_code)
                    self.assertEqual(json.loads(report_path.read_bytes())["check_status"], expected_status)
                    if content is None:
                        self.assertFalse(destination.exists())
                    else:
                        self.assertEqual(destination.read_bytes(), content)

    def test_export_check_rejects_collision_without_corpus_surfaces(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir).resolve()
            destination = vault / "export.json"
            destination.write_bytes(b"preserve existing bytes")
            args = ["--vault", str(vault), "--out", "export.json", "--check"]
            checked = invoke_cli_main(export_main, [*args, "--check-out", "export.json"])
            self.assertEqual(checked.exit_code, 2)
            self.assertIn("--check-out must not refer", checked.stderr)
            self.assertEqual(destination.read_bytes(), b"preserve existing bytes")
            checked = invoke_cli_main(export_main, [*args, "--check-out", "report.json"])
            self.assertEqual(checked.exit_code, 0)
            self.assertEqual(
                json.loads((vault / "report.json").read_bytes())["check_status"], "not_applicable",
            )
            self.assertEqual(destination.read_bytes(), b"preserve existing bytes")

    def test_cli_writes_relative_out_under_vault(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            launcher = Path(temp_dir) / "launcher"
            vault.mkdir()
            launcher.mkdir()
            seed_minimal_vault(vault)

            completed = invoke_cli_main(
                sync_main,
                [
                    "--vault",
                    str(vault),
                    "--out",
                    "reports/raw-registry/shard-policy-sync.json",
                    "--write",
                ],
                cwd=launcher,
            )
            self.assertEqual(completed.exit_code, 0, msg=completed.stderr or completed.stdout)

            report_path = vault / "reports" / "raw-registry" / "shard-policy-sync.json"
            self.assertTrue(report_path.exists())
            payload = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["$schema"], SCHEMA_PATH)
            self.assertEqual(payload["status"], "pass")

    def test_cli_write_refuses_absent_shard_root_without_mutating_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir) / "vault"
            vault.mkdir()
            seed_minimal_vault(vault)
            policy_path = vault / "ops" / "policies" / "wiki-maintainer-policy.yaml"
            before = policy_path.read_text(encoding="utf-8")
            shutil.rmtree(vault / "system" / "system-raw-registry")
            stderr = io.StringIO()

            with contextlib.redirect_stderr(stderr):
                exit_code = sync_main(["--vault", str(vault), "--write"])

            self.assertEqual(exit_code, 1)
            self.assertIn("raw registry shard root is absent", stderr.getvalue())
            self.assertEqual(policy_path.read_text(encoding="utf-8"), before)
