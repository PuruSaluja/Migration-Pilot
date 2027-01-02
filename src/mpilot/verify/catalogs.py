"""The version ranges a workspace keeps in one place, its *catalogs*: in `pnpm-workspace.yaml` for
pnpm and in `.yarnrc.yml` for yarn 4. A manifest then says `catalog:` or `catalog:<name>`.

Only the text of a range is replaced, so comments and layout stay as they were.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Final

import yaml

PREFIX: Final = "catalog:"
_DEFAULT: Final = "default"


@dataclass(frozen=True)
class Entry:
    value: str
    start: int
    end: int
    quote: str | None  # the quotes around it
    #: False for one with an anchor or a tag, or over several lines.
    plain: bool


def name_of(value: str) -> str | None:
    """The catalog a range such as `catalog:react18` stands for; None for another range."""
    if not value.startswith(PREFIX):
        return None
    return value.removeprefix(PREFIX).strip() or _DEFAULT


def read(text: str) -> dict[tuple[str, str], Entry]:
    """(catalog, package) -> its range. Empty for a file that is not usable YAML: the package
    manager says what is wrong with it."""
    try:
        root = yaml.compose(text, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return {}
    found = {}
    for key, value in _members(root):
        if key == "catalog":
            tables = [(_DEFAULT, value)]
        elif key == "catalogs":
            tables = [*_members(value)]
        else:
            continue
        for catalog, table in tables:
            for package, node in _members(table):
                if isinstance(node, yaml.ScalarNode):
                    found[catalog, package] = _entry(text, node)
    return found


def _members(node: yaml.Node | None) -> Iterator[tuple[str, yaml.Node]]:
    for key, value in node.value if isinstance(node, yaml.MappingNode) else ():
        if isinstance(key, yaml.ScalarNode):
            yield key.value, value


def _entry(text: str, node: yaml.ScalarNode) -> Entry:
    start, end = node.start_mark.index, node.end_mark.index
    quote = node.style if node.style in ("'", '"') else None
    written = text[start:end]
    # An anchor is part of the node, and every alias of it is this same node.
    plain = written == f"{quote or ''}{node.value}{quote or ''}"
    return Entry(node.value, start, end, quote, plain)


def set_ranges(text: str, ranges: Mapping[tuple[str, str], str]) -> str:
    """`text` with the ranges of (catalog, package) replaced; all of them are `plain`."""
    entries = read(text)
    for key in sorted(ranges, key=lambda k: entries[k].start, reverse=True):
        entry, value = entries[key], ranges[key]
        if entry.quote == '"':
            value = json.dumps(value)
        elif entry.quote or not value.startswith(("^", "~")):
            value = f"'{value}'"  # a bare 18 would be a number
        text = text[: entry.start] + value + text[entry.end :]
    return text
