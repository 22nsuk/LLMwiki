from __future__ import annotations

import datetime as dt
import unittest
from pathlib import Path

import yaml

from ops.scripts.core.yaml_runtime import (
    WikiLoader,
    YamlKeyCollision,
    dump_simple_yaml,
    parse_simple_yaml,
    yaml_ignores_line,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class YamlRuntimeTest(unittest.TestCase):
    def test_wiki_loader_does_not_mutate_global_safe_loader_resolvers(self) -> None:
        def has_timestamp_resolver(loader_cls: type[yaml.SafeLoader]) -> bool:
            for resolvers in loader_cls.yaml_implicit_resolvers.values():
                for tag, _regexp in resolvers:
                    if tag == "tag:yaml.org,2002:timestamp":
                        return True
            return False

        self.assertIsNot(yaml.SafeLoader.yaml_implicit_resolvers, WikiLoader.yaml_implicit_resolvers)
        self.assertTrue(has_timestamp_resolver(yaml.SafeLoader))
        self.assertFalse(has_timestamp_resolver(WikiLoader))

    def test_unquoted_url_list_item_stays_string(self) -> None:
        text = (FIXTURES / "yaml" / "unquoted-url-list.yaml").read_text(encoding="utf-8")
        data = parse_simple_yaml(text)
        self.assertEqual(data["items"], ["https://example.com/path?a=1"])

    def test_block_scalar_is_supported(self) -> None:
        text = (FIXTURES / "yaml" / "block-scalar.yaml").read_text(encoding="utf-8")
        data = parse_simple_yaml(text)
        self.assertEqual(data["note"], "line one\nline two\n")
        self.assertEqual(data["aliases"], ["alpha", "beta"])

    def test_yaml_ignores_line_tells_a_comment_from_block_string_text(self) -> None:
        lines = [
            "title: |",
            "    #### text of the title",
            "  #### a comment: outdented from the text, it ends the block string",
            'status: "kept"',
        ]

        self.assertFalse(yaml_ignores_line(lines, 1))
        self.assertTrue(yaml_ignores_line(lines, 2))
        self.assertFalse(yaml_ignores_line(lines, 3))
        # Text that does not parse has no comments to tell apart.
        self.assertFalse(yaml_ignores_line(["broken: [", "# comment"], 1))

    def test_timestamp_tags_and_date_like_strings_survive_both_readers(self) -> None:
        data = {"values": ["2025-12-03", dt.date(2025, 12, 3), dt.datetime(2025, 12, 3, tzinfo=dt.UTC)]}
        serialized = dump_simple_yaml(data)
        self.assertEqual(parse_simple_yaml(serialized), data)
        self.assertEqual(yaml.safe_load(serialized), data)

    def test_rewrite_keeps_typed_keys_and_same_key_merge_overrides(self) -> None:
        text = "base: &base {true: old}\nextra: {<<: *base, true: new, 'true': text}\n"
        self.assertEqual(parse_simple_yaml(text, for_rewrite=True)["extra"], {True: "new", "true": "text"})

    def test_rewrite_rejects_duplicate_explicit_mapping_keys(self) -> None:
        cases = (
            "title: first\ntitle: second\n",
            "extra: {name: first, name: second}",
            "extra: {1: first, 0x1: second}",
            "extra: {yes: first, true: second}",
            "extra: {<<: {name: first, name: second}}",
            "extra: {<<: {name: first}, <<: {name: second}}",
            "key: &key duplicate\nextra: {*key : first, duplicate: second}",
            'extra: {=: first, "=": second}',
            "extra: !!set {blue, blue}",
            "extra: {.nan: first, .NaN: second}",
        )
        for text in cases:
            with self.subTest(text=text):
                # The tolerant read interface remains compatible.
                self.assertIsInstance(parse_simple_yaml(text), dict)
                with self.assertRaisesRegex(YamlKeyCollision, "duplicate YAML keys"):
                    parse_simple_yaml(text, for_rewrite=True)

    def test_rewrite_preserves_merge_precedence_and_reused_aliases(self) -> None:
        text = (
            "base: &base {name: base}\n"
            "middle: &middle {<<: *base, name: middle}\n"
            "first: {<<: *middle, name: first}\n"
            "second: {<<: [*middle, *base], name: second}\n"
            "third: {<<: [*middle, *base]}\n"
            "roles: !!pairs [{role: author}, {role: editor}]\n"
        )
        expected = {
            "base": {"name": "base"},
            "middle": {"name": "middle"},
            "first": {"name": "first"},
            "second": {"name": "second"},
            "third": {"name": "middle"},
            "roles": [("role", "author"), ("role", "editor")],
        }
        parsed = parse_simple_yaml(text, for_rewrite=True)
        self.assertEqual(parsed, expected)
        self.assertEqual(parse_simple_yaml(dump_simple_yaml(parsed), for_rewrite=True), expected)

    def test_unquoted_date_like_scalar_stays_string(self) -> None:
        data = parse_simple_yaml("created: 2026-04-13\n")
        self.assertEqual(data["created"], "2026-04-13")


if __name__ == "__main__":
    unittest.main()
