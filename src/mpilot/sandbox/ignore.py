"""`.gitignore` patterns, matched as git matches them (SPEC §9.5 Diff).

The walk asks about one file or folder at a time, parents first, and never enters a folder that
is left out. So a rule here says only whether it is about *this* path, as git's own rules do;
libraries that also match everything below a path get `*` followed by `!*.py` wrong.

A line that is not understood must never hide a file git would show: it is skipped, or, if it
brings files back (`!`), it brings back everything.

Names are compared as bytes, one byte for `?`, as git does. Patterns come from a stranger's
repository, so no pattern may take long: no nested backtracking.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

#: No path is longer (Linux), so no useful line is either.
MAX_LINE_BYTES: Final = 4096


class _NotUnderstoodError(ValueError):
    pass


@dataclass(frozen=True)
class _Rule:
    #: One regex per path segment; None = any number of folders (`**`), and at the end what is
    #: below, not the folder itself. A pattern without a slash is one segment, compared with the
    #: last name only.
    segments: tuple[re.Pattern[bytes] | None, ...]
    brings_back: bool = False
    dirs_only: bool = False
    name_only: bool = False

    def matches(self, names: Sequence[bytes], *, is_dir: bool) -> bool:
        if self.dirs_only and not is_dir:
            return False
        if self.name_only:
            only = self.segments[0]
            return only is not None and only.fullmatch(names[-1]) is not None
        at = name = 0
        retry: tuple[int, int] | None = None  # after the last `**`: the segment, the name
        while name < len(names):
            segment = self.segments[at] if at < len(self.segments) else _NOTHING
            if segment is None:
                at += 1
                retry = (at, name)
            elif segment.fullmatch(names[name]):
                at, name = at + 1, name + 1
            elif retry is not None:
                at, name = retry[0], retry[1] + 1
                retry = (at, name)
            else:
                return False
        return at == len(self.segments)


_NOTHING: Final = re.compile(rb"(?!)")
_ANYTHING: Final = re.compile(rb".*", re.DOTALL)
_ALL_BACK: Final = _Rule((_ANYTHING,), brings_back=True, name_only=True)


class IgnoreFile:
    """The lines of one `.gitignore`. Paths are relative to its folder."""

    def __init__(self, lines: Sequence[str]) -> None:
        rules = []
        for line in lines:
            try:
                rule = _parse(line)
            except _NotUnderstoodError:
                rule = _ALL_BACK if line.startswith("!") else None
            if rule is not None:
                rules.append(rule)
        self._rules = tuple(reversed(rules))

    def check(self, path: str, *, is_dir: bool) -> bool | None:
        """True: left out. False: brought back. None: no line is about this path."""
        names = path.encode("utf-8", "surrogateescape").split(b"/")
        for rule in self._rules:  # the last one that matches decides
            if rule.matches(names, is_dir=is_dir):
                return not rule.brings_back
        return None


def _parse(line: str) -> _Rule | None:
    pattern = _without_trailing_spaces(line).encode("utf-8", "surrogateescape")
    if not pattern or pattern.startswith(b"#"):
        return None
    if len(pattern) > MAX_LINE_BYTES or b"\0" in pattern or b"\n" in pattern:
        raise _NotUnderstoodError
    brings_back = pattern.startswith(b"!")
    pattern = pattern.removeprefix(b"!")
    dirs_only = pattern.endswith(b"/")
    pattern = pattern.removesuffix(b"/")
    name_only = b"/" not in pattern
    parts = pattern.removeprefix(b"/").split(b"/")
    segments: list[re.Pattern[bytes] | None] = []
    for part in parts:
        if len(part) > 1 and not part.strip(b"*") and not name_only:
            segments.append(None)
        elif part.endswith(b"**") and not name_only:
            raise _NotUnderstoodError  # `a**/b`: here git's `**` may cross folders, or not
        else:
            segments.append(_segment(part))
    return _Rule(tuple(segments), brings_back, dirs_only, name_only)


def _without_trailing_spaces(line: str) -> str:
    """`\\ ` at the end is a blank that belongs to the name."""
    end = i = 0
    while i < len(line):
        escaped = line[i] == "\\"
        i += 2 if escaped else 1
        if escaped or line[i - 1] != " ":
            end = i
    return line[:end]


def _segment(glob: bytes) -> re.Pattern[bytes]:
    """The regex of one path segment."""
    chunks = [b""]  # between the stars
    i = 0
    while i < len(glob):
        char = glob[i : i + 1]
        i += 1
        if char == b"*":
            if chunks[-1] or len(chunks) == 1:
                chunks.append(b"")
        elif char == b"?":
            chunks[-1] += b"."
        elif char == b"[":
            allowed, i = _character_class(glob, i)
            chunks[-1] += allowed
        elif char == b"\\":
            if i == len(glob):
                raise _NotUnderstoodError
            chunks[-1] += re.escape(glob[i : i + 1])
            i += 1
        else:
            chunks[-1] += re.escape(char)
    first, *rest = chunks
    if rest:
        # The first place where a chunk fits is as good as any other, so it is never tried again.
        middle = b"".join(b"(?>.*?" + chunk + b")" for chunk in rest[:-1])
        first += middle + b".*" + rest[-1]
    return re.compile(first, re.DOTALL)


def _character_class(glob: bytes, i: int) -> tuple[bytes, int]:
    """The regex of the class whose `[` is before `i`, and where the class ends."""
    negated = glob[i : i + 1] in (b"!", b"^")
    i += negated
    ranges = []
    start, last = i, None
    while True:
        if i >= len(glob) or glob[i : i + 2] == b"[:":  # no end, or a named class
            raise _NotUnderstoodError
        if glob[i] == ord("]") and i > start:
            break
        is_range = glob[i] == ord("-") and last is not None and glob[i + 1 : i + 2] != b"]"
        i += is_range
        i += glob[i : i + 1] == b"\\"
        if i >= len(glob):
            raise _NotUnderstoodError
        first = last if is_range and last is not None else glob[i]
        if first <= glob[i]:
            ranges.append(b"\\x%02x-\\x%02x" % (first, glob[i]))
        last = None if is_range else glob[i]
        i += 1
    return b"[" + (b"^" if negated else b"") + b"".join(ranges) + b"]", i + 1
