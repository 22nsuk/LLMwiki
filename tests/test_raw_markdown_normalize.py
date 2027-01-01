from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from typing import BinaryIO
from unittest.mock import patch

from ops.scripts.core.frontmatter_runtime import (
    parse_frontmatter,
    read_page_frontmatter,
)
from ops.scripts.core.runtime_context import RuntimeContext
from ops.scripts.core.schema_constants_runtime import (
    RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH,
)
from ops.scripts.core.schema_runtime import load_schema, validate_with_schema
from ops.scripts.registry import raw_markdown_runtime
from ops.scripts.registry.raw_intake_source_quality import extract_clean_lead
from ops.scripts.registry.raw_markdown_normalize import build_report, main
from ops.scripts.registry.raw_markdown_runtime import (
    apply_raw_markdown_normalization,
    normalize_raw_markdown_file,
    raw_normalization_recovery_root,
    split_frontmatter,
    write_raw_markdown_updates,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def fixed_context() -> RuntimeContext:
    return RuntimeContext(
        display_timezone=dt.UTC,
        clock=lambda: dt.datetime(2026, 4, 15, 3, 45, tzinfo=dt.UTC),
    )


def _recovery_backup(vault: Path, path: Path) -> Path:
    info = path.stat()
    return raw_normalization_recovery_root(vault) / f"{info.st_dev:x}-{info.st_ino:x}" / "original.bak"


class RawMarkdownNormalizeTest(unittest.TestCase):
    def test_normalizer_adds_frontmatter_and_required_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            path = raw_dir / "sample.md"
            path.write_text(
                """Title: Example Story

URL Source: https://example.com/2026/04/10/example-story

Markdown Content:
# Example Story

Body text.
""",
                encoding="utf-8",
            )

            result = normalize_raw_markdown_file(vault, path)

            self.assertTrue(result.changed)
            self.assertEqual(
                result.metadata,
                {
                    "title": "Example Story",
                    "source": "https://example.com/2026/04/10/example-story",
                    "published": "2026-04-10",
                    "created": "unknown",
                },
            )
            self.assertNotIn("Markdown Content:", result.text)
            self.assertTrue(result.text.startswith("---\n"))

    def test_write_preserves_setext_title_after_transport_headers(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for title, underline in [("Article heading", "==="), ("Title: An article", "---")]:
                with self.subTest(title=title):
                    body = f"{title}\n{underline}\n\nBody text.\n"
                    path.write_text("Title: Capture\nURL Source: https://example.org\n\nMarkdown Content:\n" + body)
                    apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(split_frontmatter(path.read_text())[2], "\n" + body)
                    self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_keeps_header_like_paragraph_after_content_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for body in ("Title: Article material\nSample body\n",
                         "Title: Tutorial example\nMarkdown Content:\nExample body.\n",
                         "Title: `inline example\nMarkdown Content:\nend`\n"):
                with self.subTest(body=body):
                    path.write_text("Title: Feed title\nURL Source: https://example.org\nMarkdown Content:\n\n" + body)
                    apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(split_frontmatter(path.read_text())[2], "\n" + body)
                    self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_explicit_boundary_preserves_duplicate_body_title_across_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            body = "Title: Feed title\n\nArticle body.\n"
            path.write_text("Title: Feed title\nURL Source: https://example.org\nMarkdown Content:\n\n" + body)
            apply_raw_markdown_normalization(vault, path)
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)
            self.assertTrue(path.read_text().endswith(body))

    def test_normalizer_uses_unknown_when_dates_are_not_extractable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            path = raw_dir / "snapshot.md"
            path.write_text(
                """# Snapshot: Demo
- URL: https://github.com/example/demo/blob/main/README.md

## Key excerpts
- one
""",
                encoding="utf-8",
            )

            result = normalize_raw_markdown_file(vault, path)

            self.assertEqual(result.metadata["title"], "Snapshot: Demo")
            self.assertEqual(result.metadata["source"], "https://github.com/example/demo/blob/main/README.md")
            self.assertEqual(result.metadata["published"], "unknown")
            self.assertEqual(result.metadata["created"], "unknown")

    def test_normalizer_removes_transport_cookie_and_blob_noise(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            path = raw_dir / "example-press-release.md"
            path.write_text(
                """Title: Example Compute Signs Multi-Year Agreement with Sample Cloud to Add Hosting Capacity

URL Source: https://example.com/resources/blog/example-compute-signs-multi-year-agreement-with-sample-cloud

Markdown Content:
# Example Compute Signs Multi-Year Agreement with Sample Cloud to Add Hosting Capacity

[](https://www.cookiebot.com/en/what-is-behind-powered-by-cookiebot/)

This website uses cookies

![Logo](blob:http://localhost/banner)

Allow all Customize Allow selection Deny

1.   [Resources](https://example.com/resources)

5.   Example Compute Signs Multi-Year Agreement with Sample Cloud to Add Hosting Capacity

# Example Compute Signs Multi-Year Agreement with Sample Cloud to Add Hosting Capacity

Example Compute - 11/3/2025

![Image](blob:http://localhost/123)

Body text.
""",
                encoding="utf-8",
            )

            result = normalize_raw_markdown_file(vault, path)

            self.assertEqual(
                result.removed_noise_classes,
                ["transport_header", "cookie_banner", "blob_localhost"],
            )
            self.assertNotIn("cookiebot.com", result.text)
            self.assertNotIn("blob:http://localhost", result.text)
            self.assertNotIn("Allow all Customize Allow selection Deny", result.text)
            self.assertIn("Body text.", result.text)
            path.write_text(result.text, encoding="utf-8")
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_preserves_article_text_and_cookie_examples(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for excerpt in (
                'The notice read "This website uses cookies" during the study.',
                "This website uses cookies",
                "This website uses cookies\n\nIndependent findings.\n\nAllow all Customize Allow selection Deny",
                "```text\nThis website uses cookies\nAllow all Customize Allow selection Deny\n```",
            ):
                with self.subTest(excerpt=excerpt):
                    body = f"# Consent study\n\n{excerpt}\n\n## Results\nThe survey ran for six months.\n"
                    path.write_text(body, encoding="utf-8")
                    result = apply_raw_markdown_normalization(vault, path)
                    self.assertNotIn("cookie_banner", result.removed_noise_classes)
                    self.assertTrue(path.read_text(encoding="utf-8").endswith(body))

    def test_metadata_repair_preserves_types_and_first_code_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "example.md"
            body = "    total = 4\n    print(total)\n"
            path.write_text(
                "---\ntitle: Example\nsource: https://example.org\n"
                "provenance: {edition: 2, verified: false}\nsamples: [1, 2]\n---\n\n" + body,
                encoding="utf-8",
            )
            apply_raw_markdown_normalization(vault, path)
            _, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
            self.assertEqual(metadata["provenance"], {"edition": 2, "verified": False})
            self.assertEqual(metadata["samples"], [1, 2])
            self.assertEqual(written_body, "\n" + body)
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_removes_complete_checkbox_banners_and_preserves_article_lists(self) -> None:
        banner = "This website uses cookies\n\n- [x]\n- [x]\n\nAllow all Customize Allow selection Deny"
        article = banner.replace("- [x]\n- [x]", "- [x]\n- Findings")
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            compact = banner.replace("\n\n", "\n")
            header = "---\n# Curator note\ntitle: Article\nsource: example\npublished: unknown\ncreated: unknown\n---\n"
            path.write_text(f"{header}\n{banner}\n\n{article}\n\n{compact}\n", encoding="utf-8", newline="\r\n")
            result = apply_raw_markdown_normalization(vault, path)
            self.assertEqual(result.removed_noise_classes, ["cookie_banner"])
            self.assertEqual(path.read_bytes(), f"{header}\n{article}\n".encode())
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_report_preserves_typed_yaml_and_code_examples(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "source.md"
            body = "    Title: Example\n    print(value)\n\n```md\n![Photo](blob:http://localhost/123)\n```\n"
            path.write_text(
                "---\ntitle: Example\nsource: https://example.org\n"
                "signature: !!binary SGVsbG8=\nlabels: !!set {red: null, blue: null}\n"
                "credits: !!omap [{lead: Alice}, {review: Bob}]\n"
                "roles: !!pairs [{role: author}, {role: editor}]\n"
                "history: [!!timestamp 2025-12-03, 2025-12-04]\n"
                "provenance:\n  sample: |\n    first\n    second\n---\n\n" + body,
                encoding="utf-8",
            )
            main(["--vault", str(vault), "--path", path.name, "--write", "--report-out", "report.json"])
            _, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
            self.assertEqual(written_body, "\n" + body)
            self.assertEqual(metadata["history"], [dt.date(2025, 12, 3), "2025-12-04"])
            self.assertEqual(metadata["provenance"]["sample"], "first\nsecond\n")
            self.assertEqual(metadata["credits"], [("lead", "Alice"), ("review", "Bob")])
            self.assertEqual(metadata["roles"], [("role", "author"), ("role", "editor")])
            self.assertIn("!!omap", path.read_text())
            self.assertIn("!!pairs", path.read_text())
            self.assertEqual(metadata["created"], "unknown")
            self.assertEqual(metadata["signature"], b"Hello")
            self.assertEqual(metadata["labels"], {"blue", "red"})
            rendered = json.loads((vault / "report.json").read_bytes())
            self.assertEqual(rendered["results"][0]["metadata"]["signature"], "SGVsbG8=")
            self.assertEqual(rendered["results"][0]["metadata"]["labels"], ["blue", "red"])
            self.assertEqual(rendered["results"][0]["metadata"]["history"], ["2025-12-03", "2025-12-04"])
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_preview_hash_matches_write_across_hash_seeds(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            source = vault / "article.md"
            source.write_text("---\nlabels: !!set {cyan, green, blue, red, white, 42, '42'}\n---\nBody.\n")
            command = [sys.executable, "-m", "ops.scripts.registry.raw_markdown_normalize",
                       "--vault", str(vault), "--path", source.name]
            for seed, args in [("1", []), ("2", ["--write"])]:
                subprocess.run([*command, "--report-out", f"{seed}.json", *args], check=True,
                               env={**os.environ, "PYTHONHASHSEED": seed}, cwd=REPO_ROOT, timeout=30)
            written = hashlib.sha256(source.read_bytes()).hexdigest()
            for seed in ("1", "2"):
                report = json.loads((vault / f"{seed}.json").read_bytes())
                self.assertEqual(report["results"][0]["post_sha256"], written)
            self.assertEqual(split_frontmatter(source.read_text())[1]["labels"],
                             {"cyan", "green", "blue", "red", "white", 42, "42"})

    def test_batch_plans_one_write_per_file_and_rejects_conflicting_aliases(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        for link in ("symlink", "hardlink"):
            with self.subTest(link=link), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                raw = vault / "raw"
                raw.mkdir(exist_ok=True)
                source, alias = raw / "a.md", raw / "b.md"
                source.write_text("# Shared title\n")
                if link == "hardlink":
                    alias.hardlink_to(source)
                else:
                    try:
                        alias.symlink_to(source)
                    except OSError as exc:
                        if getattr(exc, "winerror", None) == 1314:
                            self.skipTest("symlink creation requires Windows privileges")
                        raise
                args = ["--vault", str(vault), "--report-out", "report.json"]
                for flags in ([], ["--write"]):
                    main([*args, *flags])
                    report = json.loads((vault / "report.json").read_bytes())
                    self.assertEqual(report["stats"]["file_count"], 2)
                    self.assertEqual(report["stats"]["changed_count"], 1)
                digest = hashlib.sha256(source.read_bytes()).hexdigest()
                self.assertEqual([row["post_sha256"] for row in report["results"]], [digest, digest])
                self.assertTrue(source.samefile(alias))
                main([*args, "--write"])
                saved = (vault / "report.json").read_bytes()
                self.assertEqual(json.loads(saved)["stats"]["changed_count"], 0)
                # With no title, each filename supplies a different fallback.
                source.write_text("Body only.\n")
                earlier = raw / "0.md"
                earlier.write_text("# Earlier\n")
                for flags in ([], ["--write"]):
                    with self.assertRaisesRegex(ValueError, "conflicting normalization"):
                        main([*args, *flags])
                    self.assertEqual(earlier.read_text(), "# Earlier\n")
                    self.assertEqual(source.read_text(), "Body only.\n")
                    self.assertEqual((vault / "report.json").read_bytes(), saved)

    def test_unreportable_metadata_preserves_sources_and_report(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            raw = vault / "raw"
            raw.mkdir(exist_ok=True)
            first, second = raw / "first.md", raw / "second.md"
            first.write_text("# First\n")
            report = vault / "report.json"
            report.write_text("{}")
            cases = [
                ("extra: {!!timestamp 2025-01-02: first, '2025-01-02': second}", "duplicate JSON key"),
                ("extra: {42: first, '42': second}", "duplicate JSON key"),
                ("extra: {true: boolean case, 1: integer case}", "colliding YAML keys"),
                ("title: first\ntitle: second", "duplicate YAML keys"),
                ("extra: {name: first, name: second}", "duplicate YAML keys"),
                ("extra: {<<: {name: first, name: second}}", "duplicate YAML keys"),
                ("extra: &own [*own]", "holds itself"),
                # Only the copy would get the new date.
                ("&own\ncreated: May 15, 2024\nmirror: *own", "holds itself"),
                ("samples: !!set {.inf}", "JSON compliant"),
                (r'extra: "\uD800"', "surrogates not allowed"),
            ]
            for field, error in cases:
                with self.subTest(field=field):
                    source = f"---\n{field}\n---\nBody.\n"
                    second.write_text(source)
                    for flags in ([], ["--write"]):
                        with self.assertRaisesRegex(ValueError, error):
                            main(["--vault", str(vault), "--report-out", "report.json", *flags])
                        self.assertEqual(first.read_text(), "# First\n")
                        self.assertEqual(second.read_text(), source)
                        self.assertEqual(report.read_text(), "{}")

    def test_report_destination_cannot_replace_a_normalized_source(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        for alias_kind in ("direct", "hardlink", "symlink"):
            with self.subTest(alias=alias_kind), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                seed_minimal_vault(vault)
                raw = vault / "raw"
                raw.mkdir(exist_ok=True)
                earlier, source = raw / "a.md", raw / "b.md"
                earlier.write_bytes(b"# Earlier\n")
                source.write_bytes(b"# Source\n")
                destination = source
                if alias_kind != "direct":
                    destination = vault / "report.json"
                    if alias_kind == "hardlink":
                        destination.hardlink_to(source)
                    else:
                        try:
                            destination.symlink_to(source)
                        except OSError as exc:
                            if getattr(exc, "winerror", None) == 1314:
                                self.skipTest("symlink creation requires Windows privileges")
                            raise
                for target in ("raw", "raw/b.md"):
                    for flags in ([], ["--write"]):
                        with self.subTest(target=target, write=bool(flags)):
                            with self.assertRaisesRegex(ValueError, "report would overwrite a source file"):
                                main([
                                    "--vault", str(vault), "--path", target,
                                    "--report-out", destination.relative_to(vault).as_posix(), *flags,
                                ])
                            self.assertEqual(earlier.read_bytes(), b"# Earlier\n")
                            self.assertEqual(source.read_bytes(), b"# Source\n")
                            self.assertEqual(destination.read_bytes(), b"# Source\n")
                            self.assertTrue(source.samefile(destination))

    def test_report_destination_cannot_overwrite_unselected_raw_or_add_raw_artifacts(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            raw = vault / "raw"
            raw.mkdir(exist_ok=True)
            source, other, binary = raw / "source.md", raw / "other.md", raw / "capture.bin"
            source.write_bytes(b"# Source\r\n")
            other.write_bytes(b"# Other\r\n")
            binary.write_bytes(b"\x00\xff")
            alias = vault / "alias.json"
            alias.hardlink_to(binary)
            missing = raw / "new-report.json"
            for destination in (other, binary, missing, alias):
                for flags in ([], ["--write"]):
                    with self.subTest(destination=destination.name, write=bool(flags)):
                        error = "overwrite a raw file" if destination == alias else "raw directory"
                        with self.assertRaisesRegex(ValueError, error):
                            main([
                                "--vault", str(vault), "--path", "raw/source.md",
                                "--report-out", str(destination), *flags,
                            ])
                        self.assertEqual(source.read_bytes(), b"# Source\r\n")
                        self.assertEqual(other.read_bytes(), b"# Other\r\n")
                        self.assertEqual(binary.read_bytes(), b"\x00\xff")
                        self.assertEqual(alias.read_bytes(), b"\x00\xff")
                        self.assertTrue(alias.samefile(binary))
                        self.assertFalse(missing.exists())
                        self.assertFalse(raw_normalization_recovery_root(vault).exists())

            report = vault / "report.json"
            main(["--vault", str(vault), "--path", "raw/source.md", "--report-out", str(report)])
            main(["--vault", str(vault), "--path", "raw/source.md", "--report-out", str(report), "--write"])
            self.assertEqual(json.loads(report.read_bytes())["stats"]["changed_count"], 1)
            self.assertEqual(other.read_bytes(), b"# Other\r\n")
            self.assertEqual(binary.read_bytes(), b"\x00\xff")

    def test_banner_closes_before_article_within_paragraph(self) -> None:
        opening = "This website uses cookies"
        closing = "Allow all Customize Allow selection Deny"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for controls in ("", "- [x]\n- [x]\n"):
                with self.subTest(controls=controls):
                    source = f"\u00a0\n\n\u00a0\nIntro.\n{opening}\n{controls}{closing}\nArticle.\n"
                    path.write_text(source, encoding="utf-8")
                    result = apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(result.removed_noise_classes, ["cookie_banner"])
                    self.assertEqual(split_frontmatter(path.read_text())[2], "\n\u00a0\n\n\u00a0\nIntro.\nArticle.\n")
                    self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_noise_goes_from_a_paragraph_with_a_line_that_looks_blank_at_an_end(self) -> None:
        banner = "This website uses cookies\nAllow all Customize Allow selection Deny\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            # Parser versions differ in which of these they keep as text of the paragraph.
            for blank in ("\u00a0\n", "\u3000\n", "\u0085\n", "\u00a0\n\u3000\n"):
                for noise_class, before, noise, after in (
                    ("cookie_banner", f"{blank}Intro.\n", banner, "Article.\n"),
                    ("cookie_banner", "Intro.\n", banner, f"Article.\n{blank}"),
                    ("blob_localhost", f"{blank}Intro.\n", "blob:http://localhost/123\n", f"Article.\n{blank}"),
                    ("transport_header", "", "Title: Feed title\nMarkdown Content:\n", f"{blank}\nArticle.\n"),
                ):
                    with self.subTest(noise_class=noise_class, before=before, after=after):
                        path.write_text(before + noise + after, encoding="utf-8")
                        result = apply_raw_markdown_normalization(vault, path)
                        self.assertEqual(result.removed_noise_classes, [noise_class])
                        self.assertEqual(split_frontmatter(path.read_text(encoding="utf-8"))[2], f"\n{before}{after}")
                        self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_lines_that_look_blank_do_not_shift_the_row_that_is_removed(self) -> None:
        # A parser can drop such lines at one end of a paragraph and keep them at the other.
        example = "Intro.\nAn example: `begin\nblob:http://localhost/123\nend` here.\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for above, below in product(("", "\u0085\n" * 2, "\u00a0\n" * 2, "\u00a0\n\u0085\n"), repeat=2):
                with self.subTest(above=above, below=below):
                    path.write_text(f"{above}{example}{below}", encoding="utf-8")
                    result = apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(result.removed_noise_classes, [])
                    self.assertIn(example, path.read_text(encoding="utf-8"))

    def test_lines_that_look_blank_part_transport_headers_as_empty_lines_do(self) -> None:
        headers = ("Title: Feed title", "URL Source: https://example.org/report", "Markdown Content:")
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for blank in ("", "\u00a0", "\u3000", "\u0085"):
                for lines in (
                    (blank, *headers), (blank, "", *headers), (headers[0], blank, *headers[1:]), (*headers[:2], blank),
                ):
                    for heading in ("", "Title: A heading\n===\n\n"):
                        with self.subTest(lines=lines, heading=heading):
                            path.write_text("\n".join(lines) + f"\n\n{heading}Article text.\n", encoding="utf-8")
                            result = apply_raw_markdown_normalization(vault, path)
                            self.assertEqual(result.removed_noise_classes, ["transport_header"])
                            text = path.read_text(encoding="utf-8")
                            self.assertNotIn("URL Source:", text)
                            self.assertTrue(text.endswith(f"\n{heading}Article text.\n"), text)
                            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)
                for underline in ("---", "==="):
                    with self.subTest(blank=blank, underline=underline):
                        # Only a title directly above an underline belongs to it.
                        rest = f"{blank}\n{underline}\n\nArticle text.\n"
                        path.write_text("\n".join(headers) + f"\n{rest}", encoding="utf-8")
                        result = apply_raw_markdown_normalization(vault, path)
                        self.assertEqual(result.removed_noise_classes, ["transport_header"])
                        self.assertEqual(
                            split_frontmatter(path.read_text(encoding="utf-8"))[2].lstrip(), rest.lstrip(),
                        )
                        self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_tag_named_in_an_attribute_protects_nothing(self) -> None:
        banner = "This website uses cookies\nAllow all Customize Allow selection Deny\n"
        article = (
            "The library will extend evening opening hours on weekdays following a six-week trial, "
            "and the council allocated funding for additional staff."
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for name, title in (
                *product(("span", "help-tip_v2.1", "math-\u03b1", "script\u1680-panel"), ("<code @x>", "<code>", "<script>", "<style>", "<!-- x")),
                ("span data=it's", "<code>"),
            ):
                tag = f'{name} @click="go" title="{title}"'
                with self.subTest(tag=tag):
                    help_text = f"Text <{tag}>Help</{name.split(' ')[0]}>.\n"
                    source = f"{help_text}\nblob:http://localhost/123\n\n{banner}\n{article}\n"
                    self.assertEqual(extract_clean_lead(source, min_chars=100), article)
                    path.write_text(source, encoding="utf-8")
                    result = apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(result.removed_noise_classes, ["cookie_banner", "blob_localhost"])
                    self.assertEqual(
                        split_frontmatter(path.read_text(encoding="utf-8"))[2], f"\n{help_text}\n\n\n{article}\n",
                    )

    def test_text_that_holds_no_tags_ends_with_its_own_tag(self) -> None:
        banner = "This website uses cookies\nAllow all Customize Allow selection Deny\n"
        article = "The library will extend evening opening hours on weekdays following a six-week trial."
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for field, attribute, text in product(
                ("textarea", "title", "iframe"),
                ("", " @x"),
                ('<script @load="ready">', "<samp>x</samp>", "<samp @x></samp>", "a\n\nb <script @x>"),
            ):
                with self.subTest(field=field, attribute=attribute, text=text):
                    example = f"Edit <{field}{attribute}>{text}</{field}>.\n"
                    source = f"{example}\nblob:http://localhost/123\n\n{banner}\n{article}\n"
                    self.assertEqual(extract_clean_lead(source, min_chars=80), article)
                    path.write_text(source, encoding="utf-8")
                    apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(
                        split_frontmatter(path.read_text(encoding="utf-8"))[2], f"\n{example}\n\n\n{article}\n",
                    )

    def test_start_tag_that_commonmark_reads_as_text_protects_what_it_quotes(self) -> None:
        blob = "blob:http://localhost/123\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for name, attributes in (
                ("code", " @x"), ("code", ' class="a"\u00a0id="b"'), ("code", "\n\u3000\nhidden"), ("Q", " cite='a>b' @x"),
                ("code", " title=it's @x"),
            ):
                tag = f"<{name}{attributes}>"
                with self.subTest(tag=tag):
                    example = f"An example: {tag}\n{blob}</{name}> ends.\n"
                    path.write_text(f"{example}{blob}Article. Literal `<code @x>` only.\n{blob}", encoding="utf-8")
                    apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(
                        split_frontmatter(path.read_text(encoding="utf-8"))[2],
                        f"\n{example}Article. Literal `<code @x>` only.\n",
                    )

    def test_tags_are_read_whatever_whitespace_stands_in_them(self) -> None:
        blob = "blob:http://localhost/123\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for name, space in product(("code", "q", "textarea"), (" ", "\t", "\f")):
                for attribute in ("", f'{space}title="a"\u00a0lang=en'):
                    with self.subTest(name=name, space=space, attribute=attribute):
                        example = f"An example: <{name}{attribute}>\n{blob}</{name}{space}> ends.\n"
                        path.write_text(f"{example}{blob}Article.\n", encoding="utf-8")
                        apply_raw_markdown_normalization(vault, path)
                        self.assertEqual(
                            split_frontmatter(path.read_text(encoding="utf-8"))[2], f"\n{example}Article.\n",
                        )

    def test_blob_cleanup_respects_multiline_inline_syntax(self) -> None:
        url = "blob:http://localhost/123"
        image = f"![Photo]({url})"
        examples = f"`Example:\n{image}\nend`\n\n[Download](\n{url}\n)\n\n[Label\n{image}\nend](target)"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            path.write_text(f"{examples}\nFirst.\n{image}\n{url}\nLast.\n", encoding="utf-8")
            result = apply_raw_markdown_normalization(vault, path)
            self.assertEqual(result.removed_noise_classes, ["blob_localhost"])
            self.assertEqual(split_frontmatter(path.read_text())[2], f"\n{examples}\nFirst.\nLast.\n")
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_preserves_noise_examples_inside_html(self) -> None:
        banner = "This website uses cookies\nAllow all Customize Allow selection Deny"
        blob = "blob:http://localhost/123"
        examples = (
            f'Quoted <Q cite="a>b">\n{banner}\n</Q> here.\n'
            f"Example <code>\n{blob}\n</code> continues.\n"
            f"Spans paragraphs <q><q>nested</q>\n\n{banner}\n\n</q> ends.\n"
            f"<pre><code>\n\n{blob}\n\n</code></pre>\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            path.write_text(f"{examples}\nLiteral `<q>` only.\n{banner}\n{blob}\nArticle.\n")
            result = apply_raw_markdown_normalization(vault, path)
            self.assertEqual(result.removed_noise_classes, ["cookie_banner", "blob_localhost"])
            self.assertEqual(split_frontmatter(path.read_text())[2], f"\n{examples}\nLiteral `<q>` only.\nArticle.\n")
            self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_write_preserves_html_spanning_markdown_blocks(self) -> None:
        banner = "This website uses cookies\nAllow all Customize Allow selection Deny"
        examples = (
            f'Code example <code\n\nclass="sample">\n{banner}\n</code> ends.',
            f'Code example <code\n\n\u3000\nclass="sample">\n{banner}\n</code> ends.',
            f"Code example <code\n\ndata-path=docs\u00a0/v1>\n{banner}\n</code> ends.",
            f"Editorial note <!-- comment\n\n{banner}\n\n--> ends.",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "article.md"
            for example in examples:
                with self.subTest(example=example):
                    path.write_text(f"{banner}\n\n{example}\n\n{banner}\n\nArticle.\n")
                    apply_raw_markdown_normalization(vault, path)
                    self.assertEqual(split_frontmatter(path.read_text())[2], f"\n{example}\n\n\nArticle.\n")
                    self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_date_repair_retains_the_other_fields_explicit_timestamp(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "article.md"
            for field, value, expected in (
                ("published", "2020-03-05", dt.date(2020, 3, 5)),
                ("created", "2020-03-05T08:10:00+02:00", dt.datetime.fromisoformat("2020-03-05T08:10:00+02:00")),
            ):
                with self.subTest(field=field):
                    path.write_text(f"---\ntitle: Article\nsource: example\n{field}: !!timestamp {value}\n---\nBody.\n")
                    report = build_report(vault, path, write=True, context=fixed_context())
                    metadata = split_frontmatter(path.read_text())[1]
                    self.assertEqual(metadata[field], expected)
                    self.assertEqual(metadata["created" if field == "published" else "published"], "unknown")
                    self.assertEqual(json.loads(json.dumps(report))["results"][0]["metadata"][field], value)
                    self.assertFalse(apply_raw_markdown_normalization(vault, path).changed)

    def test_normalizer_leaves_compliant_file_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            path = raw_dir / "clean.md"
            text = """---
title: "Already Clean"
source: "https://example.com/clean"
published: "unknown"
created: "unknown"
---

# Already Clean

Body text.
"""
            for newline in (b"\n", b"\r\n", b"\r"):
                with self.subTest(newline=newline):
                    original = text.encode().replace(b"\n", newline)
                    path.write_bytes(original)
                    result = apply_raw_markdown_normalization(vault, path)
                    self.assertFalse(result.changed)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(result.text.encode(), original)
                    digest = hashlib.sha256(original).hexdigest()
                    self.assertEqual((result.pre_sha256, result.post_sha256), (digest, digest))

    def test_newline_edit_invalidates_planned_write(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "sample.md"
            path.write_bytes(b"# Sample\n")
            plan = normalize_raw_markdown_file(vault, path)
            edited = b"# Sample\r\n"
            path.write_bytes(edited)
            with self.assertRaisesRegex(ValueError, "source changed since normalization"):
                plan.write_if_changed(path)
            self.assertEqual(path.read_bytes(), edited)

            preview = build_report(vault, path, write=False)["results"][0]
            written = build_report(vault, path, write=True)["results"][0]
            self.assertEqual(written, preview)
            self.assertEqual(written["pre_sha256"], hashlib.sha256(edited).hexdigest())
            self.assertEqual(written["post_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertNotIn(b"\r", path.read_bytes())

    def test_partial_write_failure_restores_original_bytes_and_inode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path, alias = vault / "source.md", vault / "alias.md"
            original = b"# Original\r\n"
            path.write_bytes(original)
            alias.hardlink_to(path)
            path.chmod(0o640)
            before = path.stat()
            plan = normalize_raw_markdown_file(vault, path)
            writer = raw_markdown_runtime._write_source_bytes

            def fail_normalized_write(handle: BinaryIO, content: bytes) -> None:
                if content == plan.text.encode("utf-8"):
                    handle.seek(0)
                    handle.write(b"partial")
                    handle.truncate()
                    raise OSError("injected partial write")
                writer(handle, content)

            backup_dir = raw_normalization_recovery_root(vault)
            with (
                patch.object(raw_markdown_runtime, "_write_source_bytes", side_effect=fail_normalized_write),
                self.assertRaisesRegex(OSError, "injected partial write"),
            ):
                plan.write_if_changed(path)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(alias.read_bytes(), original)
            self.assertEqual(path.stat().st_ino, before.st_ino)
            self.assertEqual(path.stat().st_mode, before.st_mode)
            self.assertTrue(path.samefile(alias))
            self.assertFalse(backup_dir.exists())

            plan.write_if_changed(path)
            self.assertEqual(alias.read_bytes(), plan.text.encode("utf-8"))
            self.assertEqual(path.stat().st_ino, before.st_ino)
            self.assertEqual(path.stat().st_mode, before.st_mode)
            self.assertFalse(backup_dir.exists())

    def test_failed_restore_retains_original_and_blocks_retry(self) -> None:
        from ops.scripts.registry.raw_registry_runtime import build_raw_sha256_index

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw = vault / "raw"
            raw.mkdir()
            path, alias = raw / "source.md", raw / "alias.md"
            original = b"# Original\r\n"
            path.write_bytes(original)
            alias.hardlink_to(path)
            plan = normalize_raw_markdown_file(vault, path)

            def fail_write(handle: BinaryIO, content: bytes) -> None:
                handle.seek(0)
                handle.write(b"# Damaged\n")
                handle.truncate()
                raise OSError("injected write failure")

            with (
                patch.object(raw_markdown_runtime, "_write_source_bytes", side_effect=fail_write),
                self.assertRaisesRegex(OSError, "recovery backup retained"),
            ):
                plan.write_if_changed(path)
            backup = _recovery_backup(vault, path)
            self.assertEqual(backup.read_bytes(), original)
            recovery_info = json.loads((backup.parent / "source.json").read_bytes())
            self.assertEqual(recovery_info["source"], str(path.resolve()))
            self.assertEqual(recovery_info["pre_sha256"], hashlib.sha256(original).hexdigest())
            # The saved raw bytes must not become an additional raw artifact.
            self.assertNotIn(hashlib.sha256(original).hexdigest(), build_raw_sha256_index(vault))
            damaged = path.read_bytes()
            retry = normalize_raw_markdown_file(vault, alias)
            self.assertTrue(retry.changed)
            with self.assertRaises(FileExistsError):
                retry.write_if_changed(alias)
            self.assertEqual(backup.read_bytes(), original)
            self.assertEqual(path.read_bytes(), damaged)
            self.assertEqual(alias.read_bytes(), damaged)

    def test_failed_backup_sync_does_not_modify_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "source.md"
            original = b"# Original\r\n"
            path.write_bytes(original)
            plan = normalize_raw_markdown_file(vault, path)
            with (
                patch.object(raw_markdown_runtime, "_sync_directory", side_effect=OSError("backup sync failed")),
                self.assertRaisesRegex(OSError, "backup sync failed"),
            ):
                plan.write_if_changed(path)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(raw_normalization_recovery_root(vault).exists())

    def test_interrupt_after_write_restores_original(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "source.md"
            original = b"# Original\r\n"
            path.write_bytes(original)
            plan = normalize_raw_markdown_file(vault, path)
            writer = raw_markdown_runtime._write_source_bytes

            def interrupt_after_write(handle: BinaryIO, content: bytes) -> None:
                writer(handle, content)
                if content == plan.text.encode("utf-8"):
                    raise KeyboardInterrupt("injected interrupt")

            with (
                patch.object(raw_markdown_runtime, "_write_source_bytes", side_effect=interrupt_after_write),
                self.assertRaisesRegex(KeyboardInterrupt, "injected interrupt"),
            ):
                plan.write_if_changed(path)
            self.assertEqual(path.read_bytes(), original)
            self.assertFalse(raw_normalization_recovery_root(vault).exists())

    def test_post_write_verification_failure_retains_recovery_and_rolls_back_earlier_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            first, second = vault / "a.md", vault / "b.md"
            first.write_bytes(b"# First\r\n")
            second.write_bytes(b"# Second\r\n")
            plans = [(path, normalize_raw_markdown_file(vault, path)) for path in (first, second)]
            writer = raw_markdown_runtime._write_source_bytes
            second_content = plans[1][1].text.encode("utf-8")
            first_backup = _recovery_backup(vault, first)
            second_backup = _recovery_backup(vault, second)

            def corrupt_second_write(handle: BinaryIO, content: bytes) -> None:
                writer(handle, b"# Unexpected bytes\n" if content == second_content else content)

            with (
                patch.object(raw_markdown_runtime, "_write_source_bytes", side_effect=corrupt_second_write),
                self.assertRaisesRegex(OSError, "recovery backup retained"),
            ):
                write_raw_markdown_updates(plans)
            self.assertEqual(first.read_bytes(), b"# First\r\n")
            self.assertFalse(first_backup.parent.exists())
            # Verification cannot distinguish unexpected storage bytes from an
            # intervening edit; preserve both the current bytes and the original.
            self.assertEqual(second.read_bytes(), b"# Unexpected bytes\n")
            self.assertEqual(second_backup.read_bytes(), b"# Second\r\n")
            with self.assertRaises(FileExistsError):
                normalize_raw_markdown_file(vault, second).write_if_changed(second)

    def test_batch_preflight_rejects_replaced_source_even_with_same_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            first, second = vault / "a.md", vault / "b.md"
            first.write_bytes(b"# First\n")
            second.write_bytes(b"# Second\n")
            plans = [(path, normalize_raw_markdown_file(vault, path)) for path in (first, second)]
            replacement = vault / "replacement.tmp"
            replacement.write_bytes(second.read_bytes())
            replacement.replace(second)
            with self.assertRaisesRegex(ValueError, "source changed since normalization"):
                write_raw_markdown_updates(plans)
            self.assertEqual(first.read_bytes(), b"# First\n")
            self.assertEqual(second.read_bytes(), b"# Second\n")
            self.assertFalse(raw_normalization_recovery_root(vault).exists())

    def test_batch_write_failure_rolls_back_and_retains_conflicting_source_backup(self) -> None:
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                self._assert_batch_write_failure(conflict=conflict)

    def _assert_batch_write_failure(self, *, conflict: bool) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            raw = vault / "raw"
            raw.mkdir(exist_ok=True)
            first, second = raw / "a.md", raw / "b.md"
            first.write_bytes(b"# First\r\n")
            second.write_bytes(b"# Second\r\n")
            report = vault / "report.json"
            report.write_bytes(b"{}")
            second_plan = normalize_raw_markdown_file(vault, second)
            writer = raw_markdown_runtime._write_source_bytes
            first_backup = _recovery_backup(vault, first)
            second_backup = _recovery_backup(vault, second)

            def fail_second_write(handle: BinaryIO, content: bytes) -> None:
                self.assertEqual(first_backup.read_bytes(), b"# First\r\n")
                self.assertEqual(second_backup.read_bytes(), b"# Second\r\n")
                if content == second_plan.text.encode("utf-8"):
                    if conflict:
                        first.write_bytes(b"# Newer edit\n")
                    handle.seek(0)
                    handle.write(b"partial")
                    handle.truncate()
                    raise OSError("injected second write failure")
                writer(handle, content)

            with (
                patch.object(raw_markdown_runtime, "_write_source_bytes", side_effect=fail_second_write),
                self.assertRaisesRegex(OSError, "rollback/cleanup issues" if conflict else "injected second write failure"),
            ):
                main(["--vault", str(vault), "--write", "--report-out", "report.json"])
            self.assertEqual(second.read_bytes(), b"# Second\r\n")
            self.assertFalse(second_backup.parent.exists())
            self.assertEqual(report.read_bytes(), b"{}")
            if conflict:
                self.assertEqual(first.read_bytes(), b"# Newer edit\n")
                self.assertEqual(first_backup.read_bytes(), b"# First\r\n")
            else:
                self.assertEqual(first.read_bytes(), b"# First\r\n")
                self.assertFalse(first_backup.parent.exists())

    def test_batch_with_existing_recovery_dir_rejects_even_unchanged_source(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            raw = vault / "raw"
            raw.mkdir(exist_ok=True)
            first, second = raw / "a.md", raw / "b.md"
            first.write_bytes(b"# First\n")
            second.write_bytes(b"# Second\n")
            apply_raw_markdown_normalization(vault, second)
            unchanged = second.read_bytes()
            backup = _recovery_backup(vault, second)
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"# Saved original\n")
            with self.assertRaisesRegex(FileExistsError, "recovery directory already exists"):
                main(["--vault", str(vault), "--write", "--report-out", "report.json"])
            self.assertEqual(first.read_bytes(), b"# First\n")
            self.assertEqual(second.read_bytes(), unchanged)
            self.assertEqual(backup.read_bytes(), b"# Saved original\n")
            self.assertFalse((vault / "report.json").exists())

    def test_report_cannot_overwrite_recovery_data(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "source.md"
            path.write_bytes(b"# Source\n")
            backup = _recovery_backup(vault, path)
            backup.parent.mkdir(parents=True)
            backup.write_bytes(b"# Saved original\n")
            for flags in ([], ["--write"]):
                with self.assertRaisesRegex(ValueError, "reserved recovery directory"):
                    main([
                        "--vault", str(vault), "--path", path.name,
                        "--report-out", backup.relative_to(vault).as_posix(), *flags,
                    ])
                self.assertEqual(path.read_bytes(), b"# Source\n")
                self.assertEqual(backup.read_bytes(), b"# Saved original\n")

    def test_normalizer_flags_replacement_char_for_manual_review(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            raw_dir = vault / "raw"
            raw_dir.mkdir()
            path = raw_dir / "replacement.md"
            path.write_text(
                """---
title: "Example Transit Corridor Overview"
source: "https://example.org/analysis/special_topics/Example_Transit_Corridor_Overview/"
published:
created: "2026-04-13"
---

**Last Updated:** January 5, 2026 | [Notes](#endnotes) |

bad � text
""",
                encoding="utf-8",
            )

            result = normalize_raw_markdown_file(vault, path)

            self.assertTrue(result.manual_review_required)
            self.assertEqual(result.manual_review_reasons, ["replacement_char"])
            self.assertIn("�", result.text)
            self.assertEqual(result.metadata["published"], "2026-01-05")

    def test_unreadable_frontmatter_is_reported_instead_of_doubled(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        block = (
            "---\n"
            'title: "Recorded Title"\n'
            'source: "https://example.com/recorded"\n'
            'published: "2024-05-01"\n'
            'created: "2024-05-02"\n'
            "---\n"
        )
        body = "\n# Recorded Title\n\nBody text.\n"
        cases = {
            "byte order mark": "\ufeff" + block + body,
            "leading blank line": "\n" + block + body,
            "whitespace-only line, then three spaces before the delimiter": " \t\n   " + block + body,
            "zero-width space after opening delimiter": "---\u200b\n" + block[4:] + body,
            "left-to-right mark after opening delimiter": "---\u200e\n" + block[4:] + body,
            "no-break space before opening delimiter": "\u00a0" + block + body,
            "line of no-break space above the block": "\u00a0\n" + block + body,
            "line of form feed above the block": "\f\n" + block + body,
            "line of zero-width space above the block": "\u200b\n" + block + body,
            "blank line, then a line of ideographic space": "\n\u3000\n" + block + body,
            "no closing delimiter": block[:-4] + body,
            "unquoted colon in title": block.replace('"Recorded Title"', "Recorded: Title") + body,
        }
        schema = load_schema(REPO_ROOT / RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH)
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "recorded.md"
            for name, text in cases.items():
                with self.subTest(case=name):
                    original = text.encode("utf-8")
                    path.write_bytes(original)
                    self.assertFalse(split_frontmatter(text)[0])

                    report = build_report(vault, path, write=True, context=fixed_context())

                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(validate_with_schema(report, schema), [])
                    self.assertEqual(report["stats"]["changed_count"], 0)
                    self.assertEqual(report["stats"]["manual_review_count"], 1)
                    row = report["results"][0]
                    self.assertFalse(row["changed"])
                    self.assertEqual(row["post_sha256"], row["pre_sha256"])
                    self.assertFalse(row["frontmatter_present_before"])
                    self.assertEqual(row["metadata"], {})
                    self.assertEqual(row["removed_noise_classes"], [])
                    self.assertTrue(row["manual_review_required"])
                    self.assertEqual(row["manual_review_reasons"][0], "unreadable_frontmatter")

    def test_spacing_after_a_delimiter_is_read_as_every_other_reader_reads_it(self) -> None:
        fields = 'title: "Recorded Title"\nsource: "https://example.com/recorded"\npublished: "2024-05-01"\n'
        body = "\n# Recorded Title\n\nBody text.\n"
        cases = {
            "space after opening delimiter": f"--- \n{fields}---\n{body}",
            "no-break space after opening delimiter": f"---\u00a0\n{fields}---\n{body}",
            "space and ideographic space after opening delimiter": f"--- \u3000\n{fields}---\n{body}",
            "space after closing delimiter": f"---\n{fields}---  \n{body}",
            "space after closing delimiter, Windows line ends": f"---\n{fields}---  \n{body}".replace("\n", "\r\n"),
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "recorded.md"
                path.write_bytes(text.encode("utf-8"))
                self.assertEqual(split_frontmatter(text)[1:], (parse_frontmatter(text), body))

                result = apply_raw_markdown_normalization(vault, path)

                # "created" is missing, so the header is written again, once.
                self.assertTrue(result.changed)
                self.assertNotIn("unreadable_frontmatter", result.manual_review_reasons)
                written = path.read_text(encoding="utf-8")
                self.assertEqual(written.count("---\n"), 2)
                self.assertEqual(written.count("Recorded Title"), 2)
                metadata, written_body = read_page_frontmatter(written)
                self.assertEqual(written_body, body)
                self.assertEqual(
                    {key: metadata[key] for key in ("title", "source", "published")},
                    {"title": "Recorded Title", "source": "https://example.com/recorded", "published": "2024-05-01"},
                )

    def test_a_header_that_is_only_read_with_other_spacing_is_not_rewritten(self) -> None:
        # Readers pass over such spacing. A rewrite would replace the header by
        # what was read, so there the file stays as it is and goes to review.
        rest = "source: https://example.com/recorded\n---\n\n# Recorded\n\nBody text.\n"
        cases = {
            "an indented field under a name with a number sign": "\u00a0#tag: keep\n  title: A\n",
            "an indented field under a comment": "# note\n  title: A\n",
            "an indented field": "  title: A\n",
            "a tab on a blank line": "\t\ntitle: A\n",
            "a separator in a comment": "\t# note\u2028title: A\n",
        }
        for name, fields in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "sample.md"
                text = f"---\n{fields}{rest}"
                path.write_text(text, encoding="utf-8")

                result = apply_raw_markdown_normalization(vault, path)

                self.assertFalse(result.changed)
                self.assertEqual(result.manual_review_reasons[0], "unreadable_frontmatter")
                self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_frontmatter_is_still_added_when_the_file_does_not_open_with_a_delimiter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "sample.md"
            path.write_text("# Sample\n\nFirst part.\n\n---\n\nSecond part.\n", encoding="utf-8")

            result = apply_raw_markdown_normalization(vault, path)

            self.assertTrue(result.changed)
            self.assertNotIn("unreadable_frontmatter", result.manual_review_reasons)
            present, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
            self.assertTrue(present)
            self.assertEqual(metadata["title"], "Sample")
            self.assertEqual(written_body, "\n# Sample\n\nFirst part.\n\n---\n\nSecond part.\n")

    def test_indented_code_block_at_the_top_is_normalized_as_body(self) -> None:
        code_block = "---\n{indent}title: shown as code\n{indent}---\n"
        rest = "\n# Article about headers\n\nBody text.\n"
        cases = {
            "four spaces": "    " + code_block.format(indent="    ") + rest,
            "tab": "\t" + code_block.format(indent="\t") + rest,
            "blank line, then four spaces": "\n    " + code_block.format(indent="    ") + rest,
            # The mark is not part of the first line, so the indentation counts.
            "byte order mark, then four spaces": "\ufeff    " + code_block.format(indent="    ") + rest,
            "byte order mark, then tab": "\ufeff\t" + code_block.format(indent="\t") + rest,
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "sample.md"
                path.write_text(text, encoding="utf-8")

                result = apply_raw_markdown_normalization(vault, path)

                self.assertTrue(result.changed)
                self.assertNotIn("unreadable_frontmatter", result.manual_review_reasons)
                present, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
                self.assertTrue(present)
                self.assertEqual(metadata["title"], "Article about headers")
                self.assertEqual(written_body.lstrip("\n"), text.lstrip("\n"))

    def test_a_line_that_shows_nothing_above_the_opening_dashes_is_a_blank_line(self) -> None:
        # A line holding only a no-break space looks blank, so the "---" under
        # it opens like frontmatter, as it does under a line of spaces. Without
        # a block to read the file is left as it is and goes to manual review.
        rest = "---\n\nBody text from https://example.com/article\n"
        cases = {
            "no-break space": "\u00a0\n" + rest,
            "form feed": "\f\n" + rest,
            "ideographic space after a blank line": "\n\u3000\n" + rest,
            "spaces and a tab": " \t\n" + rest,
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "sample.md"
                path.write_bytes(text.encode("utf-8"))

                result = apply_raw_markdown_normalization(vault, path)

                self.assertFalse(result.changed)
                self.assertEqual(result.manual_review_reasons[0], "unreadable_frontmatter")
                self.assertEqual(path.read_bytes(), text.encode("utf-8"))

    def test_text_above_the_opening_dashes_keeps_them_from_being_a_delimiter(self) -> None:
        rest = "---\n\nBody text from https://example.com/article\n"
        cases = {
            "word": "Intro\n" + rest,
            "word after a line of no-break space": "\u00a0\nIntro\n" + rest,
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "sample.md"
                path.write_text(text, encoding="utf-8")

                result = apply_raw_markdown_normalization(vault, path)

                self.assertTrue(result.changed)
                self.assertNotIn("unreadable_frontmatter", result.manual_review_reasons)
                present, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
                self.assertTrue(present)
                self.assertEqual(metadata["source"], "https://example.com/article")
                self.assertIn(rest, written_body)

    def test_text_that_shows_after_the_opening_dashes_is_not_a_delimiter(self) -> None:
        rest = "\nBody text from https://example.com/article\n"
        cases = {
            "word after a space": "--- draft\n" + rest,
            "word after a no-break space": "---\u00a0draft\n" + rest,
            "four dashes": "----\n" + rest,
        }
        for name, text in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as temp_dir:
                vault = Path(temp_dir)
                path = vault / "sample.md"
                path.write_text(text, encoding="utf-8")

                result = apply_raw_markdown_normalization(vault, path)

                self.assertTrue(result.changed)
                self.assertNotIn("unreadable_frontmatter", result.manual_review_reasons)
                present, metadata, written_body = split_frontmatter(path.read_text(encoding="utf-8"))
                self.assertTrue(present)
                self.assertEqual(metadata["source"], "https://example.com/article")
                self.assertIn(text, written_body)

    def test_ambiguous_numeric_dates_are_kept_and_flagged(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        header = '---\ntitle: "Article"\nsource: "https://example.com/article"\n'
        body = "---\n\n# Article\n\nBody.\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "article.md"
            # The converter also reads a space before a one-digit day, so the
            # last three spellings are day-or-month-first questions too.
            for published, created in (
                ("05/01/2024", "13/01/2024"),
                ("2024-05-01", "5-1-2024"),
                ("05/ 1/2024", "2024-05-02"),
                ("2024-05-01", "5- 1-2024"),
                ("05/\u00a01/2024", "2024-05-02"),
            ):
                with self.subTest(published=published, created=created):
                    text = f"{header}published: {published}\ncreated: {created}\n{body}"
                    path.write_text(text, encoding="utf-8")

                    row = build_report(vault, path, write=True, context=fixed_context())["results"][0]

                    self.assertEqual(path.read_text(encoding="utf-8"), text)
                    self.assertFalse(row["changed"])
                    self.assertEqual(row["metadata"]["published"], published)
                    self.assertEqual(row["metadata"]["created"], created)
                    self.assertTrue(row["manual_review_required"])
                    self.assertIn("ambiguous_date", row["manual_review_reasons"])

            for recorded, expected in (("05/13/2024", "2024-05-13"), ("05/05/2024", "2024-05-05")):
                with self.subTest(recorded=recorded):
                    path.write_text(f"{header}published: {recorded}\ncreated: unknown\n{body}", encoding="utf-8")

                    row = build_report(vault, path, write=True, context=fixed_context())["results"][0]

                    self.assertTrue(row["changed"])
                    self.assertEqual(row["metadata"]["published"], expected)
                    self.assertNotIn("ambiguous_date", row["manual_review_reasons"])
                    self.assertEqual(split_frontmatter(path.read_text(encoding="utf-8"))[1]["published"], expected)

    def test_ambiguous_date_keeps_its_recorded_value_with_outer_whitespace(self) -> None:
        from tests.minimal_vault_runtime import seed_minimal_vault

        title = 'title: "Article"\n'
        source = 'source: "https://example.com/article"\n'
        body = "---\n\n# Article\n\nBody.\n"
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            seed_minimal_vault(vault)
            path = vault / "article.md"
            # U+0085 is a line break to a YAML reader: written bare, it comes
            # back as a space, so the value read again is what is compared.
            for recorded in (
                " 05/01/2024 ",
                "\u00a005/01/2024\u00a0",
                "  5-1-2024\t",
                "\u008505/01/2024\u0085",
                "\u202805/01/2024\u2029",
            ):
                dates = f"published: {json.dumps(recorded)}\ncreated: unknown\n"
                with self.subTest(recorded=recorded, header="complete"):
                    text = f"---\n{title}{source}{dates}{body}"
                    path.write_text(text, encoding="utf-8")

                    row = build_report(vault, path, write=True, context=fixed_context())["results"][0]

                    self.assertEqual(path.read_text(encoding="utf-8"), text)
                    self.assertFalse(row["changed"])
                    self.assertEqual(row["metadata"]["published"], recorded)
                    self.assertIn("ambiguous_date", row["manual_review_reasons"])

                # Without a title the header is written again, for the title.
                with self.subTest(recorded=recorded, header="rewritten for the title"):
                    path.write_text(f"---\n{source}{dates}{body}", encoding="utf-8")

                    row = build_report(vault, path, write=True, context=fixed_context())["results"][0]

                    self.assertTrue(row["changed"])
                    self.assertEqual(row["metadata"]["published"], recorded)
                    self.assertIn("ambiguous_date", row["manual_review_reasons"])
                    written = split_frontmatter(path.read_text(encoding="utf-8"))[1]
                    self.assertEqual(written["title"], "Article")
                    self.assertEqual(written["published"], recorded)

    def test_build_report_in_write_mode_writes_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            (vault / "ops" / "policies").mkdir(parents=True)
            (vault / "ops" / "schemas").mkdir(parents=True)
            (vault / "raw").mkdir()
            repo_root = Path(__file__).resolve().parents[1]
            (vault / "ops" / "policies" / "wiki-maintainer-policy.yaml").write_text(
                (repo_root / "ops" / "policies" / "wiki-maintainer-policy.yaml").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
            (vault / "ops" / "schemas" / "wiki-maintainer-policy.schema.json").write_text(
                (repo_root / "ops" / "schemas" / "wiki-maintainer-policy.schema.json").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
            target = vault / "raw" / "sample.md"
            target.write_text(
                "# Snapshot: Demo\n- URL: https://github.com/example/demo/blob/main/README.md\n",
                encoding="utf-8",
            )

            report = build_report(vault, vault / "raw", write=True, context=fixed_context())

            self.assertEqual(report["stats"]["file_count"], 1)
            self.assertEqual(report["stats"]["changed_count"], 1)
            self.assertEqual(report["generated_at"], "2026-04-15T03:45:00Z")
            self.assertEqual(report["$schema"], RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH)
            schema = load_schema(REPO_ROOT / RAW_MARKDOWN_NORMALIZATION_REPORT_SCHEMA_PATH)
            self.assertEqual(validate_with_schema(report, schema), [])
            self.assertTrue(target.read_text(encoding="utf-8").startswith("---\n"))

    def test_capture_review_survives_normalization_without_rewriting_article(self) -> None:
        from tests.test_raw_capture_review_runtime import ARTICLE, OTHER, TITLE

        with tempfile.TemporaryDirectory() as temp_dir:
            vault = Path(temp_dir)
            path = vault / "Orbital telescope surveys distant galaxies.md"
            body = f"# {TITLE}\n\n{ARTICLE}\n\nCopyright Example Press\n\n# Orbital telescope surveys distant galaxies\n\n{OTHER}\n"
            path.write_text(f'---\ntitle: "{TITLE}"\nsource: "https://example.com/story"\n'
                            'published: "unknown"\ncreated: "unknown"\n---\n\n' + body)
            original = path.read_bytes()
            result = normalize_raw_markdown_file(vault, path)
            self.assertEqual(result.text, original.decode())
            self.assertEqual(path.read_bytes(), original)
            self.assertTrue(result.manual_review_required)
            self.assertIn("raw_capture_multiple_articles", result.manual_review_reasons)
            self.assertIn("raw_capture_filename_title_mismatch", result.manual_review_reasons)
            apply_raw_markdown_normalization(vault, path)
            self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
