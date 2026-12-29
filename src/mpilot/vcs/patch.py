"""The hunks of `git diff-tree -p`, read as a stream (SPEC §9.5).

What changed is decided from the two trees (`HostMirror.diff`); git only says how the lines
differ. File names and contents are the repository's, so neither is trusted to end anything: a
hunk's lines are counted from its header, and a section is known by its two object ids, not by
its name (git quotes those).
"""

from __future__ import annotations

import re
from typing import IO, Final

from mpilot.models.artifacts import Hunk
from mpilot.vcs.git import GitError

#: More text than any reviewable change; NFR-8 stops a migration long before.
MAX_PATCH_BYTES: Final = 64 * 1024 * 1024

_INDEX = re.compile(rb"index ([0-9a-f]+)\.\.([0-9a-f]+)(?: [0-7]+)?\n")
_HUNK = re.compile(rb"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

#: (old, new) object ids -> hunks. The id is all zeros where a side has no file.
type Hunks = dict[tuple[str, str], list[Hunk]]


class _Lines:
    def __init__(self, out: IO[bytes]) -> None:
        self._out = out
        self._left = MAX_PATCH_BYTES
        self._held: bytes | None = None

    def next(self) -> bytes:
        """The next line with its newline, or b"" at the end."""
        if self._held is not None:
            line, self._held = self._held, None
            return line
        line = self._out.readline(self._left + 1)
        self._left -= len(line)
        if self._left < 0:
            raise GitError(f"the diff is over {MAX_PATCH_BYTES >> 20} MB of text")
        return line

    def hold(self, line: bytes) -> None:
        self._held = line


def read_hunks(out: IO[bytes]) -> Hunks:
    lines = _Lines(out)
    found: Hunks = {}
    current: list[Hunk] = []
    while line := lines.next():
        if m := _INDEX.fullmatch(line):
            current = found[m[1].decode(), m[2].decode()] = []
        elif m := _HUNK.match(line):
            current.append(_hunk(m, lines))
    return found


def _hunk(header: re.Match[bytes], lines: _Lines) -> Hunk:
    old_start, new_start = int(header[1]), int(header[3])
    old_lines = 1 if header[2] is None else int(header[2])
    new_lines = 1 if header[4] is None else int(header[4])
    old_left, new_left = old_lines, new_lines
    body: list[bytes] = []
    while old_left or new_left:
        line = lines.next()
        kind = line[:1]
        if kind not in (b" ", b"-", b"+", b"\\"):
            raise GitError("git's diff ended inside a hunk")
        old_left -= kind in (b" ", b"-")
        new_left -= kind in (b" ", b"+")
        body.append(line)
    after = lines.next()
    if after.startswith(b"\\"):  # "\ No newline at end of file", about the last line
        body.append(after)
    else:
        lines.hold(after)
    return Hunk(
        old_start=old_start,
        old_lines=old_lines,
        new_start=new_start,
        new_lines=new_lines,
        # Only shown for files that are UTF-8 as a whole (`HostMirror.diff`).
        text=b"".join(body).decode("utf-8", "replace"),
    )
