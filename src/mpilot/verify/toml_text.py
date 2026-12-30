"""Writes the settings files of a clean copy (SPEC §9.3): the standard library only reads TOML. What
`tomllib` gives for the text is what was written."""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Collection, Iterator, Mapping
from typing import Any

from mpilot.models.artifacts import FileBlob


def toml_blob(
    table: Mapping[str, Any], notes: list[str], added_to: Collection[str] = ()
) -> FileBlob:
    """`table` as a file; an empty one, and a note, if it cannot be written. `added_to`: the lists
    of tables that somebody will add one to, at the end of the file. They are written as `[[...]]`,
    and an empty one not at all. Everything else stays in its order: Poetry's choice between
    versions can depend on it."""
    try:
        text = "\n".join([*_lines(table, "", added_to), ""])
    except RecursionError:
        notes.append("the settings are nested too deeply")
        text = ""
    except ValueError:  # a number too long to write
        notes.append("the settings have a number that is too large")
        text = ""
    return FileBlob(mode="100644", data=text.encode())


def _lines(table: Mapping[str, Any], at: str, added_to: Collection[str]) -> Iterator[str]:
    later = []
    # A table ends the lines of the one it is in, so one that is not at the end is written inline.
    left = sum(1 for value in table.values() if not isinstance(value, dict))
    for key, value in table.items():
        left -= not isinstance(value, dict)
        if (isinstance(value, dict) and not left) or (
            value and _is_tables(value) and key in added_to
        ):
            later.append((f"{at}{_key(key)}", value))
        elif value != [] or key not in added_to:
            yield f"{_key(key)} = {_value(value)}"
    for name, value in later:
        for each in value if isinstance(value, list) else [value]:
            yield f"[[{name}]]" if isinstance(value, list) else f"[{name}]"
            yield from _lines(each, f"{name}.", added_to)


def _is_tables(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(each, dict) for each in value)


def _key(text: str) -> str:
    return text if re.fullmatch(r"[A-Za-z0-9_-]+", text) else _string(text)


def _string(text: str) -> str:
    """A string of JSON is one of TOML, if it has the characters themselves (but DEL)."""
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007F")


def _value(value: Any) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_value, value)) + "]"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime.date | datetime.time):
        return value.isoformat()
    return repr(value)  # a number
