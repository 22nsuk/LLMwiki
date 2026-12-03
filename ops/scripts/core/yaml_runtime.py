from __future__ import annotations

from collections.abc import Iterator
from copy import deepcopy
from typing import Any

try:
    import yaml
except ModuleNotFoundError as exc:  # pragma: no cover - dependency bootstrap
    raise RuntimeError(
        "PyYAML is required for YAML parsing. Install it with "
        "`make dev-install` or `python3 -m pip install -e .`."
    ) from exc


class WikiLoader(yaml.SafeLoader):
    # Isolate resolver mutations from yaml.SafeLoader so local timestamp handling
    # does not leak into unrelated callers that import PyYAML directly.
    yaml_implicit_resolvers = deepcopy(yaml.SafeLoader.yaml_implicit_resolvers)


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


class WikiDumper(yaml.SafeDumper):
    def represent_scalar(self, tag: str, value: str, style: str | None = None) -> yaml.ScalarNode:
        # Quoting a timestamp forces its explicit tag. SafeDumper also quotes
        # date-looking strings, so both WikiLoader and standard YAML readers agree.
        if tag == "tag:yaml.org,2002:timestamp":
            style = "'"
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
    """Distinct YAML key types that Python would collapse into one entry."""


class _RoundTripLoader(WikiLoader):
    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        # PyYAML flattens merge aliases before constructing the mapping. An
        # override of the same typed key is valid; e.g. true and 1 are distinct.
        super().flatten_mapping(node)
        tags: dict[Any, str] = {}
        for key_node, _ in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                key = self.construct_object(key_node)
                if tags.setdefault(key, key_node.tag) != key_node.tag:
                    raise YamlKeyCollision(f"colliding YAML keys at line {key_node.start_mark.line + 1}")


def dump_simple_yaml(data: dict[str, Any]) -> str:
    return yaml.dump(data, Dumper=WikiDumper, allow_unicode=True, sort_keys=False)


def parse_simple_yaml(text: str, *, for_rewrite: bool = False) -> dict[str, Any]:
    data = yaml.load(text, Loader=_RoundTripLoader if for_rewrite else WikiLoader)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("yaml root must be a mapping")
    return data
