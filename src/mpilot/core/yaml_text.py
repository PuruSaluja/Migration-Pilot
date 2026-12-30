"""Reading YAML a repository wrote.

`yaml.safe_load` runs no code, but a few hundred bytes can still fill the memory: `[*a, *a]` ten
levels deep is small while the lists are shared and huge once something walks or writes them out,
and merge keys (`<<: [*a, *a]`) are huge already while loading. Some values raise plain Python
errors (`2020-99-99`, `!!bool x`), and some cannot be written as JSON.
"""

from __future__ import annotations

from typing import Any, Final

import yaml

#: Values plus characters, with every alias written out. Files are read up to 1 MiB, so one
#: without aliases stays below it.
MAX_YAML_SIZE: Final = 4 * 1024 * 1024
MAX_MERGED_PAIRS: Final = 100_000
MAX_INT_BITS: Final = 256

#: What PyYAML raises for values that do not fit their tag, besides its own errors.
_LOAD_ERRORS: Final = (
    *(yaml.YAMLError, ValueError, LookupError, AttributeError, ArithmeticError),
    RecursionError,
)

_MERGE: Final = "tag:yaml.org,2002:merge"


class UnusableYamlError(ValueError):
    """Not valid YAML, nested too deep, or too large once its aliases are written out."""


class BoundedLoader(yaml.SafeLoader):
    """SafeLoader that stops when merge keys add up to too much."""

    _merged = 0

    def flatten_mapping(self, node: yaml.MappingNode) -> None:
        for key, value in node.value:
            if key.tag != _MERGE:
                continue
            for part in value.value if isinstance(value, yaml.SequenceNode) else [value]:
                if isinstance(part, yaml.MappingNode):
                    self.flatten_mapping(part)
                    self._merged += len(part.value)
                    if self._merged > MAX_MERGED_PAIRS:
                        raise UnusableYamlError("its merge keys add up to too much")
        super().flatten_mapping(node)


def load_yaml(text: str, loader: type[BoundedLoader] = BoundedLoader) -> Any:
    """What `yaml.safe_load` gives, or `UnusableYamlError`. Aliased parts are shared, or contain
    themselves: whoever walks the value needs a limit of their own, like the test scan's."""
    try:
        return yaml.load(text, Loader=loader)  # noqa: S506  (a SafeLoader)
    except UnusableYamlError:
        raise
    except _LOAD_ERRORS as exc:
        raise UnusableYamlError(f"not usable YAML: {type(exc).__name__}") from exc


def read_yaml(text: str, loader: type[BoundedLoader] = BoundedLoader) -> Any:
    """The value of `text`, made of what JSON has (dates and bytes become text, sets lists) and
    without shared parts, or `UnusableYamlError`."""
    value = load_yaml(text, loader)
    try:
        return _Copy().of(value)
    except RecursionError as exc:
        raise UnusableYamlError("nested too deep") from exc


class _Copy:
    def __init__(self) -> None:
        self._left = MAX_YAML_SIZE

    def of(self, value: Any) -> Any:
        self._take(1)
        if isinstance(value, dict):
            return {self._scalar(key): self.of(item) for key, item in value.items()}
        if isinstance(value, set):
            return sorted((self._scalar(item) for item in value), key=repr)
        if isinstance(value, list | tuple):
            return [self.of(item) for item in value]
        return self._scalar(value)

    def _scalar(self, value: Any) -> str | int | float | None:
        if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
            raise UnusableYamlError("a number with too many digits")
        if isinstance(value, int | float) or value is None:
            return value
        text = value if isinstance(value, str) else str(value)
        self._take(len(text))
        return text

    def _take(self, size: int) -> None:
        self._left -= size
        if self._left < 0:
            raise UnusableYamlError("too large once its aliases are written out")
