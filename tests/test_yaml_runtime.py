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
    yaml_line_is_scalar_text,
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

    def test_yaml_line_is_scalar_text_goes_by_where_the_scalar_ends(self) -> None:
        lines = [
            "title: |",
            "    #### text of the title",
            "  #### a comment: outdented from the text, it ends the block string",
            "    # a comment too, although it sits at the text's indentation",
            'status: "kept',
            '  #### text of the quoted status"',
        ]

        self.assertTrue(yaml_line_is_scalar_text(lines, 1))
        self.assertFalse(yaml_line_is_scalar_text(lines, 2))
        self.assertFalse(yaml_line_is_scalar_text(lines, 3))
        self.assertTrue(yaml_line_is_scalar_text(lines, 5))
        # Without line 2, line 3 would be text of the title. The answer for
        # line 2 must not depend on that.
        self.assertEqual(
            parse_simple_yaml("\n".join(lines)),
            {"title": "#### text of the title\n", "status": "kept #### text of the quoted status"},
        )
        self.assertEqual(
            parse_simple_yaml("\n".join([*lines[:2], *lines[3:]]))["title"],
            "#### text of the title\n# a comment too, although it sits at the text's indentation\n",
        )

    def test_timestamp_tags_and_date_like_strings_survive_both_readers(self) -> None:
        data = {"values": ["2025-12-03", dt.date(2025, 12, 3), dt.datetime(2025, 12, 3, tzinfo=dt.UTC)]}
        serialized = dump_simple_yaml(data)
        self.assertEqual(parse_simple_yaml(serialized), data)
        self.assertEqual(yaml.safe_load(serialized), data)

    def test_next_line_character_survives_a_dump_and_a_read(self) -> None:
        # Left as a bare line break inside quotes, U+0085 reads back as a space.
        for value in ("\u008505/01/2024\u0085", "first\u0085second", "\u0085", "\u0085\u0085x"):
            with self.subTest(value=value):
                data = {"published": value, value: ["as a key", value]}
                serialized = dump_simple_yaml(data)
                self.assertNotIn("\u0085", serialized)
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

    def test_the_first_of_a_list_of_merged_mappings_gives_the_value(self) -> None:
        # PyYAML 6.0.4 and 6.0.5 each read some of these otherwise.
        for name, mappings in {
            "keys of their own": "one: &one {title: one}\ntwo: &two {title: two}\n",
            "a key reused by alias": "one: &one {&key title: one}\ntwo: &two {*key : two}\n",
            "a common base": "base: &base {title: one}\none: &one {<<: *base}\ntwo: &two {<<: *base, title: two}\n",
        }.items():
            for merge, title in (("[*one, *two]", "one"), ("[*two, *one]", "two")):
                for for_rewrite in (False, True):
                    with self.subTest(name=name, merge=merge, for_rewrite=for_rewrite):
                        data = parse_simple_yaml(f"{mappings}<<: {merge}\n", for_rewrite=for_rewrite)
                        self.assertEqual(data["title"], title)

    def test_reading_keeps_the_fields_of_every_merge_key(self) -> None:
        text = "extra: {<<: {name: first, role: author}, name: own, <<: {name: second, year: 1}, <<: {year: 2}}"
        self.assertEqual(parse_simple_yaml(text)["extra"], {"name": "own", "role": "author", "year": 2})

    def test_a_merged_value_that_another_one_overrides_still_has_to_be_readable(self) -> None:
        for value in ("!!timestamp tomorrow", "!draft tomorrow"):
            for for_rewrite in (False, True):
                with self.subTest(value=value, for_rewrite=for_rewrite), self.assertRaises(ValueError):
                    parse_simple_yaml(f"<<: [{{title: one}}, {{title: {value}}}]\n", for_rewrite=for_rewrite)
        with self.assertRaises(YamlKeyCollision):
            parse_simple_yaml("<<: [{title: one}, {title: {edition: 1, edition: 2}}]\n", for_rewrite=True)

    def test_mappings_that_merge_one_another_do_not_double_in_size(self) -> None:
        levels = ["m0: &m0 {a: 0, [b]: 0}", *(f"m{i}: &m{i} {{<<: [*m{i - 1}, *m{i - 1}], a: {i}}}" for i in range(1, 40))]
        loader = WikiLoader("\n".join(levels))
        node = loader.get_single_node()
        for size, (_, mapping) in enumerate(node.value, start=2):
            loader.flatten_mapping(mapping)
            self.assertEqual(len(mapping.value), size)

    def test_only_mappings_can_be_merged(self) -> None:
        for value in ("text", "[{a: 1}, text]", "[[{a: 1}]]", ""):
            for for_rewrite in (False, True):
                with (
                    self.subTest(value=value, for_rewrite=for_rewrite),
                    self.assertRaisesRegex(ValueError, "expected a mapping or list of mappings for merging"),
                ):
                    parse_simple_yaml(f"<<: {value}\n", for_rewrite=for_rewrite)

    def test_unreadable_text_is_always_a_value_error(self) -> None:
        # Callers catch ValueError. PyYAML also raises YAMLError, KeyError,
        # IndexError, AttributeError and RecursionError for damaged text.
        for text in (
            "a: b: c\n",
            "a: !!bool maybe\n",
            "a: !!int\n",
            "a: !!float ''\n",
            "a: !!timestamp soon\n",
            "a: !!timestamp 2024-13-45\n",
            "a: " + "[" * 3000,
            "- item\n",
        ):
            for for_rewrite in (False, True):
                with self.subTest(text=text[:30], for_rewrite=for_rewrite), self.assertRaises(ValueError):
                    parse_simple_yaml(text, for_rewrite=for_rewrite)

    def test_unquoted_date_like_scalar_stays_string(self) -> None:
        data = parse_simple_yaml("created: 2026-04-13\n")
        self.assertEqual(data["created"], "2026-04-13")


if __name__ == "__main__":
    unittest.main()
