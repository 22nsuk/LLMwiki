from __future__ import annotations

import base64
import datetime as dt
import json
import math
import re
from collections.abc import Iterator
from copy import deepcopy
from functools import lru_cache
from typing import Any

try:
    import yaml
except ModuleNotFoundError as exc:  # pragma: no cover - dependency bootstrap
    raise RuntimeError(
        "PyYAML is required for YAML parsing. Install it with "
        "`make dev-install` or `python3 -m pip install -e .`."
    ) from exc


_MERGE_TAG = "tag:yaml.org,2002:merge"


class WikiLoader(yaml.SafeLoader):
    # Isolate resolver mutations from yaml.SafeLoader so local timestamp handling
    # does not leak into unrelated callers that import PyYAML directly.
    yaml_implicit_resolvers = deepcopy(yaml.SafeLoader.yaml_implicit_resolvers)

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        """Put what ``<<`` brings into a mapping in front of its own entries.

        Of a list of mappings the first that has a key gives its value. PyYAML
        6.0.4 and 6.0.5 each take a later one in some lists, so the order is
        settled here and they are left no merge key to read.
        """
        merges = [value for key, value in node.value if key.tag == _MERGE_TAG]
        if merges:
            node.value = [entry for entry in node.value if entry[0].tag != _MERGE_TAG]
            # The last entry of a key counts. The ones before it are dropped, or
            # mappings that merge one another would double at every level.
            merged: dict[Any, tuple[yaml.Node, yaml.Node]] = {}
            for value in merges:
                for source in reversed(value.value) if isinstance(value, yaml.SequenceNode) else [value]:
                    if not isinstance(source, yaml.MappingNode):
                        raise yaml.constructor.ConstructorError(
                            "while constructing a mapping", node.start_mark,
                            f"expected a mapping or list of mappings for merging, but found {source.id}",
                            source.start_mark,
                        )
                    self.flatten_mapping(source)
                    for entry in source.value:
                        key = entry[0]
                        identity = (key.tag, key.value) if isinstance(key, yaml.ScalarNode) else key
                        merged.pop(identity, None)
                        merged[identity] = entry
            node.value = [*merged.values(), *node.value]
        super().flatten_mapping(node)


def _drop_implicit_resolver(tag: str) -> None:
    for first_char, resolvers in list(WikiLoader.yaml_implicit_resolvers.items()):
        filtered = [
            (resolver_tag, regexp)
            for resolver_tag, regexp in resolvers
            if resolver_tag != tag
        ]
        if filtered:
            WikiLoader.yaml_implicit_resolvers[first_char] = filtered
        else:
            del WikiLoader.yaml_implicit_resolvers[first_char]


_drop_implicit_resolver("tag:yaml.org,2002:timestamp")


def _construct_int(loader: WikiLoader, node: yaml.ScalarNode) -> int:
    value = loader.construct_yaml_int(node)
    # Python reads and writes no decimal number of more than 4,300 digits. A
    # hexadecimal one of that size would be read, and fail where it is written.
    str(value)
    return value


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _construct_text(loader: WikiLoader, node: yaml.ScalarNode) -> str:
    # PyYAML takes "\ud83d\ude00" for two characters. Together they are one, and
    # half of such a pair is no text: no file and no report can hold it.
    value = loader.construct_yaml_str(node)
    if not _SURROGATE_RE.search(value):
        return value
    try:
        return value.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeDecodeError as exc:
        raise ValueError(f"not valid YAML: half a surrogate pair at line {node.start_mark.line + 1}") from exc


WikiLoader.add_constructor("tag:yaml.org,2002:int", _construct_int)
WikiLoader.add_constructor("tag:yaml.org,2002:str", _construct_text)


class WikiDumper(yaml.SafeDumper):
    def represent_scalar(self, tag: str, value: str, style: str | None = None) -> yaml.ScalarNode:
        # Quoting a timestamp forces its explicit tag. SafeDumper also quotes
        # date-looking strings, so both WikiLoader and standard YAML readers agree.
        if tag == "tag:yaml.org,2002:timestamp":
            style = "'"
        elif "\x85" in value:
            # PyYAML writes U+0085 into a quoted scalar as a bare line break,
            # and a reader folds that into a space. Double quotes escape it.
            style = '"'
        return super().represent_scalar(tag, value, style)


class _TaggedPairs(list[tuple[Any, Any]]):
    """SafeLoader's list of pairs, retaining the tag needed to write it back."""

    def __init__(self, tag: str) -> None:
        super().__init__()
        self.tag = tag


def _load_pairs(loader: WikiLoader, node: yaml.Node) -> Iterator[_TaggedPairs]:
    result = _TaggedPairs(node.tag)
    yield result  # Publish the collection before resolving aliases inside it.
    construct = yaml.SafeLoader.yaml_constructors[node.tag]
    generator = construct(loader, node)
    entries = next(generator)
    yield from generator
    result.extend(entries)


def _dump_pairs(dumper: WikiDumper, pairs: _TaggedPairs) -> yaml.SequenceNode:
    sequence = dumper.represent_sequence(pairs.tag, [], flow_style=False)
    for key, value in pairs:
        entry = (dumper.represent_data(key), dumper.represent_data(value))
        sequence.value.append(yaml.MappingNode("tag:yaml.org,2002:map", [entry]))
    return sequence


def _dump_set(dumper: WikiDumper, values: set[Any]) -> yaml.MappingNode:
    node = dumper.represent_set(values)
    # SafeLoader set members are hashable YAML scalars, possibly of different types.
    node.value.sort(key=lambda entry: (entry[0].tag, entry[0].value))
    return node


WikiDumper.add_representer(set, _dump_set)
for _tag in ("tag:yaml.org,2002:omap", "tag:yaml.org,2002:pairs"):
    WikiLoader.add_constructor(_tag, _load_pairs)
WikiDumper.add_representer(_TaggedPairs, _dump_pairs)


class YamlKeyCollision(ValueError):
    """YAML mapping entries that would be lost during a rewrite."""


class _RoundTripLoader(WikiLoader):
    """Keep what a header says as it is. A rewrite refuses what it cannot write itself."""

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._checked_mappings: set[yaml.MappingNode] = set()

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        # Check explicit entries before PyYAML flattens merge aliases. A
        # mapping may be visited again through an alias after it was flattened.
        # Do not mistake inherited entries and valid overrides for duplicates.
        if node not in self._checked_mappings:
            self._checked_mappings.add(node)
            seen: set[tuple[str, Any]] = set()
            for key_node, _ in node.value:
                if not isinstance(key_node, yaml.ScalarNode):
                    continue
                tag = key_node.tag
                identity: tuple[str, Any]
                if tag == _MERGE_TAG:
                    identity = (tag, None)
                elif tag == "tag:yaml.org,2002:value":
                    # SafeLoader treats the special '=' key as a string.
                    identity = ("tag:yaml.org,2002:str", key_node.value)
                else:
                    identity = (tag, self.construct_object(key_node))
                if identity in seen:
                    raise YamlKeyCollision(f"duplicate YAML keys at line {key_node.start_mark.line + 1}")
                seen.add(identity)

        # Same-typed merge overrides are valid, but Python equality must not
        # collapse distinct YAML types (for example true and 1).
        super().flatten_mapping(node)
        tags: dict[Any, str] = {}
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                key = self.construct_object(key_node)
                if tags.setdefault(key, key_node.tag) != key_node.tag:
                    raise YamlKeyCollision(f"colliding YAML keys at line {key_node.start_mark.line + 1}")


def _construct_text_as_it_is(loader: _RoundTripLoader, node: yaml.ScalarNode) -> str:
    return loader.construct_yaml_str(node)


_RoundTripLoader.add_constructor("tag:yaml.org,2002:str", _construct_text_as_it_is)


def dump_simple_yaml(data: dict[str, Any]) -> str:
    return yaml.dump(data, Dumper=WikiDumper, allow_unicode=True, sort_keys=False)


def _shown_scalar(value: Any) -> Any:
    return str(value) if isinstance(value, float) and not math.isfinite(value) else value


def json_value(value: Any, *, strict: bool = False) -> Any:
    """Return a value of a page as a JSON report can hold it.

    YAML has values that JSON has not. A tagged date, bytes, a set and a key
    that is no text have a form of their own there. For the others, a report that
    quotes a value to describe a fault takes a text that shows it: "..." where a
    list or mapping would start again inside itself, "nan" and "inf". Of two keys
    with one name it takes the last.

    With ``strict`` the value has to be told exactly. What JSON cannot tell is an
    error then, or left for the encoder to refuse.
    """

    def project(value: Any, around: tuple[int, ...]) -> Any:
        if isinstance(value, dt.date):
            return value.isoformat()
        if isinstance(value, bytes):
            return base64.b64encode(value).decode("ascii")
        if isinstance(value, set):
            return sorted((project(item, around) for item in value), key=json.dumps)
        if not isinstance(value, list | tuple | dict):
            return value if strict else _shown_scalar(value)
        if id(value) in around:
            if strict:
                raise ValueError("YAML metadata holds itself through an alias")
            return "..."
        around = (*around, id(value))
        if not isinstance(value, dict):
            return [project(item, around) for item in value]
        projected = {}
        for key, item in value.items():
            name = project(key, around)
            # JSON object names are strings, including numeric, boolean and null keys.
            if not isinstance(name, str):
                name = json.dumps(name)
            if strict and name in projected:
                raise ValueError(f"duplicate JSON key in YAML metadata: {name!r}")
            projected[name] = project(item, around)
        return projected

    return project(value, ())


# What PyYAML raises for text it cannot read, next to a plain ValueError. Its
# constructors do not check a value against an explicit tag, so "!!bool maybe"
# ends in a KeyError, "!!int" without a value in an IndexError and a
# "!!timestamp" that is none in an AttributeError. Nesting is read recursively.
_UNREADABLE_YAML = (yaml.YAMLError, ArithmeticError, AttributeError, LookupError, RecursionError, TypeError)


def parse_simple_yaml(text: str, *, for_rewrite: bool = False) -> dict[str, Any]:
    """Read a YAML mapping. Raises ValueError for any text that does not hold one."""
    try:
        data = yaml.load(text, Loader=_RoundTripLoader if for_rewrite else WikiLoader)
    except _UNREADABLE_YAML as exc:
        reason = " ".join(str(exc).split())
        raise ValueError(f"not valid YAML: {type(exc).__name__}: {reason}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("yaml root must be a mapping")
    return data


def yaml_line_is_scalar_text(lines: list[str], index: int) -> bool:
    """Tell whether ``lines[index]`` lies inside a scalar that began before it.

    Such a line is text of that scalar whatever it looks like: a line of a
    block string, or a later line of a quoted one. The scanner's own token
    positions decide it, so the lines after it cannot change the answer.
    """
    line = lines[index]
    offset = sum(len(earlier) + 1 for earlier in lines[:index]) + len(line) - len(line.lstrip())
    return any(
        token.start_mark.index < offset < token.end_mark.index
        for token in yaml.scan("\n".join(lines), Loader=yaml.SafeLoader)
        if isinstance(token, yaml.ScalarToken)
    )


_LINE_BREAK_RE = re.compile(r"\r\n|\r|\n")


def page_lines(text: str) -> list[str]:
    """Split a page at its line breaks, as ``str.splitlines`` does, and nowhere else.

    That method also splits at U+2028, U+0085, form feeds and more. In a page
    these are characters of a value, and a value put together again from such
    pieces is another one.
    """
    lines = _LINE_BREAK_RE.split(text)
    return lines if lines[-1] else lines[:-1]


def text_below(text: str, line_count: int) -> str:
    """Return what follows the first ``line_count`` lines of a page, unchanged."""
    if not line_count:  # To "split" a maximum of 0 is none.
        return text
    pieces = _LINE_BREAK_RE.split(text, maxsplit=line_count)
    return pieces[line_count] if len(pieces) > line_count else ""


FRONTMATTER_DELIMITER = "---"

# What shows nothing on a line: Unicode whitespace other than the line break,
# and the format characters without a glyph (soft hyphen, zero-width and
# direction marks, byte order mark).
_UNSEEN_FORMAT = r"\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
_UNSEEN = rf"(?:[^\S\n]|[{_UNSEEN_FORMAT}])"
_UNSEEN_NOT_INDENTATION = rf"(?:[^\S \t\n]|[{_UNSEEN_FORMAT}])"
# Lines that show nothing may come first: a line holding only a no-break
# space, say, looks blank to a person, and the block under it still reads as
# frontmatter. Four columns of indentation make the line an indented code
# block, which is body text and not a frontmatter delimiter. On the
# delimiter's own line, characters that do not show may stand before or after
# the "---". The pattern is matched after the file's byte order mark is taken
# off, so the mark cannot pass for such a character in front of an indented
# code block.
_FRONTMATTER_LIKE_START_RE = re.compile(
    rf"\A(?:{_UNSEEN}*\n)* {{0,3}}(?:{_UNSEEN_NOT_INDENTATION}{_UNSEEN}*)?---{_UNSEEN}*(?:\n|\Z)"
)


def opens_like_frontmatter(text: str) -> bool:
    """Tell whether a page opens like frontmatter to a person who reads it.

    True for every page whose first line is a delimiter, and for one where only
    blank lines or characters that show nothing keep it from being one.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").removeprefix("\ufeff")
    return _FRONTMATTER_LIKE_START_RE.match(normalized) is not None


def _is_frontmatter_delimiter(line: str) -> bool:
    # Spacing after the dashes does not show. Before them it does: an indented
    # "---" is a line of a block string or of a code block.
    return line.rstrip() == FRONTMATTER_DELIMITER


def frontmatter_closing_line(lines: list[str]) -> int | None:
    """Find the line that closes the frontmatter block opening ``lines``.

    Returns None when the first line is not a delimiter and raises ValueError
    when no line closes the block. Every reader of a page's frontmatter goes
    through here, so they agree on where the block ends.
    """
    if not lines or not _is_frontmatter_delimiter(lines[0]):
        return None
    for index in range(1, len(lines)):
        if _is_frontmatter_delimiter(lines[index]):
            return index
    raise ValueError("unterminated frontmatter block")


@lru_cache(maxsize=1)  # A page is asked for one section after another.
def page_body(text: str) -> str:
    """Return the text under a page's header, where its headings and sections stand.

    In the header a "## Source" line is a comment. Where there is no header, or
    nothing closes it, that is the whole page. The fields are not read.
    """
    try:
        closing = frontmatter_closing_line(page_lines(text))
    except ValueError:
        return text
    return text if closing is None else text_below(text, closing + 1)


# A line as PyYAML counts it, with its break. A page has fewer of them: there
# U+0085, U+2028 and U+2029 are characters of a line.
_YAML_LINE_RE = re.compile(r"[^\r\n\x85\u2028\u2029]*(?:\r\n|[\r\n\x85\u2028\u2029])")


def _parse_fields(fields: list[str]) -> dict[str, Any]:
    """Read fields, whatever the lines that look blank between and under them hold.

    PyYAML refuses such a line when it holds, say, a tab. Where it stops at one
    looking for the next field, the line is no text of a value and a comment can
    stand in its place.
    """
    fields = list(fields)
    while True:
        try:
            return parse_simple_yaml("".join(fields))
        except ValueError as exc:
            stops = (getattr(exc.__cause__, name, None) for name in ("problem_mark", "context_mark"))
            stopped_at = {mark.line for mark in stops if mark}
            odd = [index for index in stopped_at if index < len(fields) and fields[index].strip(" \n").isspace()]
            if not odd:
                raise
            for index in odd:
                fields[index] = "#\n"


def _is_the_same_yaml(one: dict[str, Any], other: dict[str, Any]) -> bool:
    # A value may hold itself through an alias, and "==" does not end there.
    try:
        return dump_simple_yaml(one) == dump_simple_yaml(other)
    except RecursionError:
        return False


def _holds_the_same_at_the_margin(fields: list[str]) -> bool:
    """Tell whether the first field holds the same without its indentation.

    It does not where "source: x", indented too, follows an indented "title:":
    the two stand side by side, and with "title:" at the margin one is a part of
    the other.
    """
    field = fields[0].lstrip(" \t")
    indentation = fields[0].removesuffix(field).expandtabs()
    at_margin = [index for index, line in enumerate(fields) if index and line[:1].strip() and line[0] != "#"]
    for below in (*at_margin, len(fields)):
        rest = fields[1:below]
        try:
            as_it_stands = _parse_fields([" " * len(indentation) + field, *rest])
            return _is_the_same_yaml(as_it_stands, _parse_fields([field, *rest]))
        except ValueError:
            continue  # The value goes on: an open quote or bracket.
    return False


def parse_frontmatter_fields(lines: list[str], *, for_rewrite: bool = False) -> dict[str, Any]:
    """Read the lines between the delimiters of a frontmatter block.

    What PyYAML reads is taken as it is. It refuses some headers for spacing that
    no value holds: in a line that looks blank, in front of a comment above the
    first field, and in front of the first field alone. Only then that spacing is
    taken off, and never anything that shows.

    A rewrite puts what is read here in the place of the header, so it takes only
    what PyYAML reads by itself. A header that it refuses stays as it is.
    """
    text = "".join(f"{line}\n" for line in lines)
    try:
        return parse_simple_yaml(text, for_rewrite=for_rewrite)
    except ValueError as exc:
        if for_rewrite:
            raise
        refusal = exc
    header = _YAML_LINE_RE.findall(text)
    # To YAML only spaces and tabs are spacing. Behind a no-break space "#tag: x" is a field.
    unindented = [line.lstrip(" \t") for line in header]
    first = next((index for index, line in enumerate(unindented) if line.strip() and line[0] != "#"), len(header))
    above = [line for line in unindented[:first] if line.strip()]
    fields = header[first:]
    readings = [[*above, *fields]]
    if fields and fields[0] != unindented[first] and _holds_the_same_at_the_margin(fields):
        readings.append([*above, unindented[first], *fields[1:]])
    for reading in readings:
        try:
            return _parse_fields(reading)
        except ValueError:
            continue
    raise refusal


def read_frontmatter_block(lines: list[str]) -> tuple[dict[str, Any], int] | None:
    """Read the frontmatter mapping that opens ``lines``.

    Returns the mapping and the number of lines the block takes, closing
    delimiter included, or None when the first line is not a delimiter. Raises
    ValueError when the block is not closed, is not valid YAML or is not a
    mapping.
    """
    closing = frontmatter_closing_line(lines)
    if closing is None:
        return None
    return parse_frontmatter_fields(lines[1:closing]), closing + 1
