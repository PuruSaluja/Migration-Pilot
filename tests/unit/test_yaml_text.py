"""Reading a repository's YAML without its aliases filling the memory (`core/yaml_text.py`)."""

from __future__ import annotations

import datetime
import json

import pytest

from mpilot.core import yaml_text
from mpilot.core.yaml_text import UnusableYamlError, load_yaml, read_yaml


def nested(levels: int, line: str) -> str:
    """`levels` lines, each of which names the one before it nine times. Eight are
    enough for the limits, and without them would still fit in the memory."""
    lines = [
        line.format(name=f"a{n}", refs=", ".join([f"*a{n - 1}"] * 9)) for n in range(1, levels)
    ]
    return "\n".join(["a0: &a0 {x: 1}", *lines])


@pytest.mark.parametrize(
    "text",
    [
        nested(8, "{name}: &{name} [{refs}]"),
        nested(8, "{name}: &{name} {{<<: [{refs}]}}"),
        "a: &a {x: *a}",
        "a: &a [*a]",
        "a: &a {<<: *a}",
        f"a: &a {'x' * 100_000}\nb: [{', '.join(['*a'] * 100)}]",
        "[" * 5000,
        "a: [",
        "a: 2020-99-99",
        "? [1]\n: x",
        "!!bool x",
        "a: 0x" + "F" * 4000,
        "? 0x" + "F" * 4000 + "\n: 1",
        "a: 1" + ":0" * 200 + ".0",
        '"\\UFFFFFFFF"',
        "!!int ''",
        "!!timestamp x",
        "a: !!python/object/apply:os.getcwd []",
        "a\x00b",
    ],
)
def test_what_cannot_be_used_is_one_error(text: str) -> None:
    with pytest.raises(UnusableYamlError):
        read_yaml(text)


def test_ordinary_yaml_is_read_as_before() -> None:
    text = """
base: &base {a: 1, b: [x, 2.5, null, true]}
more: {<<: *base, a: 2}
both: {<<: [*base, {c: 3}]}
same: *base
2020-01-01: 2021-02-03
5: !!binary aGk=
set: !!set {h, g, f, e, d, c, b, a}
"""
    value = read_yaml(text)
    base = {"a": 1, "b": ["x", 2.5, None, True]}
    assert value == {
        "base": base,
        "more": {**base, "a": 2},
        "both": {**base, "c": 3},
        "same": base,
        "2020-01-01": "2021-02-03",
        5: "b'hi'",
        "set": list("abcdefgh"),
    }
    assert value["same"] is not value["base"]
    json.dumps(value)
    assert read_yaml("") is None


def test_the_test_scan_gets_the_values_as_they_are() -> None:
    value = load_yaml("a: &a [2020-01-01, !!binary aGk=]\nb: *a\nc: !!set {x}\n")
    assert value["a"] == [datetime.date(2020, 1, 1), b"hi"]
    assert value["b"] is value["a"]
    assert value["c"] == {"x"}
    with pytest.raises(UnusableYamlError):
        load_yaml(nested(8, "{name}: &{name} {{<<: [{refs}]}}"))
    with pytest.raises(UnusableYamlError):
        load_yaml("!!bool x")


def test_a_large_file_without_aliases_is_fine(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "[" + "1," * 20_000 + "1]"
    monkeypatch.setattr(yaml_text, "MAX_YAML_SIZE", len(text))
    assert len(read_yaml(text)) == 20_001
