"""The host-owned mirror, `runs/<id>/mirror` (SPEC §9.5; A2): a bare repository no container
ever sees. Made by intake (P3-03); this module reads it. P3-06 adds the writing side of the
`Mirror` protocol (snapshots, diff, phase commits).

A commit's tree is repository content (H6), so it is read defensively: nothing is ever checked
out, the listing is streamed and capped (a few small objects can describe billions of paths),
and a path a workspace could not hold (`..`, `.git`, not UTF-8, the same name twice) refuses
the whole tree.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import IO, Final, cast

from mpilot.core.errors import InputError
from mpilot.models.artifacts import FileBlob, GitMode, TreeEntry, TreeSnapshot, check_rel_path
from mpilot.vcs.git import GitError, git, git_stream

#: Points at the run's base commit, so it stays reachable.
BASE_REF: Final = "refs/mpilot/base"
MAX_PATHS: Final = 200_000
MAX_LISTING_BYTES: Final = 64 * 1024 * 1024
MAX_TEXT_BYTES: Final = 1 << 20  # one file for `read_text`: config and source files
READ_TIMEOUT_S: Final = 300.0
_CHUNK: Final = 1 << 20

_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_REF = re.compile(r"refs/mpilot/[a-z0-9_]+(?:/[a-z0-9_]+)*")
#: git prints the 100664 of very old commits as 100644.
_MODES: Final[Mapping[str, GitMode]] = {
    "100644": "100644",
    "100755": "100755",
    "120000": "120000",
}
_SUBMODULE: Final = "160000"


class UnreadableTreeError(InputError):
    """A commit holds a tree MigrationPilot does not handle (exit 2): too many files, or a
    path no workspace may contain."""


@dataclass(frozen=True)
class _File:
    mode: GitMode
    oid: str
    size: int


@dataclass(frozen=True)
class _Listing:
    files: Mapping[str, _File]
    submodules: tuple[str, ...]


def _records(out: IO[bytes]) -> Iterator[bytes]:
    """NUL-terminated records, read within the listing cap."""
    left, total = b"", 0
    while chunk := out.read(_CHUNK):
        total += len(chunk)
        if total > MAX_LISTING_BYTES:
            raise UnreadableTreeError("the repository's file list is too large")
        *whole, left = (left + chunk).split(b"\0")
        yield from whole


def _path(raw: bytes) -> str:
    try:
        path = check_rel_path(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise UnreadableTreeError(f"file name {raw!r} is not UTF-8") from None
    except ValueError as exc:
        raise UnreadableTreeError(str(exc)) from None
    if ".git" in path.split("/"):
        raise UnreadableTreeError(f"{path!r} is inside a .git directory")
    return path


class GitTreeReader:
    """`TreeReader` over one mirror commit. Read once, then kept: a commit never changes."""

    def __init__(self, git_dir: Path, commit: str) -> None:
        self._git_dir = git_dir
        self._commit = commit

    @property
    def commit(self) -> str:
        return self._commit

    @cached_property
    def _listing(self) -> _Listing:
        files: dict[str, _File] = {}
        submodules: list[str] = []
        with git_stream(
            "ls-tree", "-r", "-z", "-l", "--full-tree", self._commit, git_dir=self._git_dir
        ) as out:
            for record in _records(out):
                meta, _, raw = record.partition(b"\t")
                mode, _kind, oid, size = meta.decode("ascii").split()
                path = _path(raw)
                if path in files or path in submodules:
                    raise UnreadableTreeError(f"{path!r} is in the tree twice")
                if mode == _SUBMODULE:
                    submodules.append(path)
                elif not size.isdigit():
                    raise GitError(f"object {oid} is missing from the mirror")
                elif mode in _MODES:
                    files[path] = _File(_MODES[mode], oid, int(size))
                else:
                    raise UnreadableTreeError(f"{path!r} has the unknown mode {mode}")
                if len(files) + len(submodules) > MAX_PATHS:
                    raise UnreadableTreeError(f"the repository has more than {MAX_PATHS} files")
        return _Listing(files, tuple(submodules))

    @property
    def submodules(self) -> tuple[str, ...]:
        """Paths of submodules. They are never fetched and are not part of `snapshot()`."""
        return self._listing.submodules

    @property
    def total_bytes(self) -> int:
        """What all files take when written out."""
        return sum(f.size for f in self._listing.files.values())

    def _contents(self) -> Iterator[tuple[str, Iterator[bytes]]]:
        """Every distinct blob, as chunks to be read before the next one is asked for."""
        oids = sorted({f.oid for f in self._listing.files.values()})
        with git_stream(
            "cat-file",
            "--batch",
            "--buffer",
            git_dir=self._git_dir,
            stdin_lines=oids,
            timeout_s=READ_TIMEOUT_S,
        ) as out:
            for oid in oids:
                header = out.readline(200).split()
                if len(header) != 3 or header[0] != oid.encode() or header[1] != b"blob":
                    raise GitError(f"object {oid} cannot be read from the mirror")
                yield oid, _chunks(out, int(header[2]))
                if out.read(1) != b"\n":
                    raise GitError(f"object {oid} was cut short")

    @cached_property
    def _snapshot(self) -> TreeSnapshot:
        hashes: dict[str, str] = {}
        for oid, chunks in self._contents():
            digest = hashlib.sha256()
            for chunk in chunks:
                digest.update(chunk)
            hashes[oid] = digest.hexdigest()
        return TreeSnapshot(
            entries={
                path: TreeEntry(mode=f.mode, sha256=hashes[f.oid])
                for path, f in self._listing.files.items()
            }
        )

    def snapshot(self) -> TreeSnapshot:
        return self._snapshot

    def paths(self) -> frozenset[str]:
        return frozenset(self._listing.files)

    def read_text(self, rel_path: str) -> str | None:
        file = self._listing.files.get(rel_path)
        if file is None or file.mode == "120000" or file.size > MAX_TEXT_BYTES:
            return None
        data = git("cat-file", "blob", file.oid, git_dir=self._git_dir)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return None if "\x00" in text else text

    def blobs(self) -> dict[str, FileBlob]:
        """Every file with its content, for `Workspace.replace_tree`."""
        data = {oid: b"".join(chunks) for oid, chunks in self._contents()}
        return {
            path: FileBlob(mode=f.mode, data=data[f.oid]) for path, f in self._listing.files.items()
        }


def _chunks(out: IO[bytes], size: int) -> Iterator[bytes]:
    while size:
        chunk = out.read(min(size, _CHUNK))
        if not chunk:
            raise GitError("the mirror's objects ended early")
        size -= len(chunk)
        yield chunk


class HostMirror:
    """The read side of `Mirror`. `HostMirror.open` for a mirror that exists (resume)."""

    def __init__(self, path: Path, base_sha: str) -> None:
        self._path = path
        self._base_sha = base_sha
        self._readers: dict[str, GitTreeReader] = {}

    @classmethod
    def open(cls, path: Path, base_sha: str) -> HostMirror:
        """Raises `GitError` unless `path` is a mirror whose base commit is `base_sha` (the one
        the run recorded)."""
        mirror = cls(path.absolute(), base_sha)
        if mirror.resolve(BASE_REF) != base_sha:
            raise GitError(f"the mirror at {path} was not made from {base_sha}")
        return mirror

    @property
    def path(self) -> Path:
        return self._path

    @property
    def base_sha(self) -> str:
        return self._base_sha

    def resolve(self, ref: str) -> str:
        """The commit of a `refs/mpilot/...` ref or a full commit id."""
        if not (_REF.fullmatch(ref) or _SHA.fullmatch(ref)):
            raise ValueError(f"not a mirror ref or commit: {ref!r}")
        out = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", git_dir=self._path)
        return out.decode("ascii").strip()

    def tree_reader(self, commit: str) -> GitTreeReader:
        if commit not in self._readers:
            if self.resolve(commit) != commit:
                raise ValueError(f"not a commit id: {commit!r}")
            self._readers[commit] = GitTreeReader(self._path, commit)
        return self._readers[commit]

    def read_tree(self, ref: str) -> Mapping[str, FileBlob]:
        return cast(Mapping[str, FileBlob], self.tree_reader(self.resolve(ref)).blobs())
