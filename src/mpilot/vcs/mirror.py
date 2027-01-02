"""The host-owned mirror, `runs/<id>/mirror` (SPEC §9.5; A2): a bare repository no container
ever sees. Made by intake (P3-03); this module reads it, and records in it what the workspace
holds (P3-06): snapshots, the diff between two of them, and the commits of the pull request.

A commit's tree is repository content (H6), so it is read defensively: nothing is ever checked
out, the listing is streamed and capped (a few small objects can describe billions of paths),
and a path a workspace could not hold (`..`, `.git`, not UTF-8, the same name twice) refuses
the whole tree.

A snapshot is built from the host's walk of the workspace alone: the blobs are written from what
the host read, the tree from the walk's paths in an index of its own. git never sees the
workspace, so nothing in there (its `.git`, ignore files, attributes) has a say. The commit is
then read back and compared with the walk: git leaves out a name it does not accept and still
reports success.
"""

from __future__ import annotations

import codecs
import ctypes
import hashlib
import os
import re
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import IO, Final, cast

from mpilot.core.errors import InputError, PathEscapeError, SnapshotError
from mpilot.models.artifacts import (
    ArtifactRules,
    ChangeKind,
    FileBlob,
    FileChange,
    GitMode,
    TreeEntry,
    TreeSnapshot,
    WorkspaceDiff,
    check_rel_path,
)
from mpilot.policy.test_files import TestFileClassifier
from mpilot.sandbox.base import Workspace
from mpilot.vcs.base import SnapshotInfo, check_phase_refs, phase_rank
from mpilot.vcs.git import GitError, git, git_stream
from mpilot.vcs.patch import Hunks, read_hunks

#: Points at the run's base commit, so it stays reachable.
BASE_REF: Final = "refs/mpilot/base"
MAX_PATHS: Final = 200_000
MAX_LISTING_BYTES: Final = 64 * 1024 * 1024
MAX_TEXT_BYTES: Final = 1 << 20  # one file for `read_text`: config and source files
READ_TIMEOUT_S: Final = 300.0
#: GitHub refuses a push with a larger file.
MAX_BLOB_BYTES: Final = 100 * 1024 * 1024
#: Files written out for git at a time, and their bytes: they pass through `/tmp`.
_BATCH_FILES: Final = 2000
_BATCH_BYTES: Final = 64 * 1024 * 1024
#: All `.gitignore` files of a commit together. Every line is tried on every path below it.
MAX_IGNORE_BYTES: Final = 1 << 20
MAX_IGNORE_LINES: Final = 10_000
#: Commits whose trees are kept in memory, the ones used last.
_KEPT_READERS: Final = 5

#: Folders that hold installed packages and caches, wherever they are (§9.5 fixed list).
CACHE_DIRS: Final = frozenset(
    {
        "node_modules",
        ".venv",
        "__pycache__",
        ".tox",
        ".nox",
        ".eggs",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".nyc_output",
    }
)
#: Folders that usually hold build output.
OUTPUT_DIRS: Final = frozenset({"dist", "build", "coverage", "htmlcov"})
#: Names a source folder may have too. In a repository that tracks files in a folder of that
#: name, none of them is left out (`artifact_dirs`).
_PLAIN_NAMES: Final = OUTPUT_DIRS | {"venv"}
#: The part of the fixed list that is not whole folders with one name.
_FIXED_PATTERNS: Final = ("*.egg-info/", "*.py[co]", ".coverage", "*.tsbuildinfo")
#: What yarn 2 to 4 write beside the packages, by what belongs together. A repository may commit any
#: of it ("zero-installs"): a group it tracks nothing of is not left in the diff.
_YARN_FILES: Final = (
    ("/.yarn/cache/",),
    ("/.yarn/unplugged/",),
    ("/.yarn/install-state.gz", "/.yarn/build-state.yml"),
    ("/.pnp.cjs", "/.pnp.js", "/.pnp.loader.mjs"),
)
_YARN_PROJECT: Final = ("yarn.lock", ".yarnrc.yml")

#: Who the commits are by. `.invalid` can never be somebody's address (RFC 2606).
_NAME: Final = "MigrationPilot"
_EMAIL: Final = "noreply@migrationpilot.invalid"
#: By `phase_rank`.
_MESSAGES: Final = (
    "chore(deps): bump dependencies",
    "refactor: apply codemods",
    "fix: adapt the code to the new version",
)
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
class BlobInfo:
    mode: GitMode
    oid: str
    size: int


@dataclass(frozen=True)
class _Listing:
    files: Mapping[str, BlobInfo]
    submodules: Mapping[str, str]  # path -> the commit it names


def artifact_dirs(tracked: frozenset[str]) -> frozenset[str]:
    """The fixed folder names for `Mirror.artifact_rules`, given the paths of the base commit."""
    source = {part for path in tracked for part in path.split("/")[:-1]}
    return CACHE_DIRS | (_PLAIN_NAMES - source)


def _yarn_patterns(tracked: frozenset[str]) -> tuple[str, ...]:
    if tracked.isdisjoint(_YARN_PROJECT):
        return ()
    return tuple(
        pattern
        for group in _YARN_FILES
        if not any(_is_at(path, pattern[1:]) for path in tracked for pattern in group)
        for pattern in group
    )


def _is_at(path: str, place: str) -> bool:
    return path.startswith(place) if place.endswith("/") else path == place


def ignored_test_files(
    ws: Workspace, rules: ArtifactRules, classifier: TestFileClassifier
) -> tuple[str, ...]:
    """Files the base commit's `.gitignore` or the names of the output folders keep out of the
    diff although they are test files or test configs (§9.5: flagged even if ignored). Folders
    of installed packages and caches are not searched. A test run makes some itself, so the
    caller compares with what was there before the first edit. Caller holds `Sandbox.frozen()`."""
    seen = ws.walk_tree(rules).entries
    wider = {"gitignore": (), "fixed_dirs": rules.fixed_dirs - OUTPUT_DIRS}
    everything = ws.walk_tree(rules.model_copy(update=wider)).entries
    return tuple(
        path
        for path in sorted(everything.keys() - seen.keys())
        if classifier.is_test_file(path) or classifier.is_test_config(path)
    )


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
        files: dict[str, BlobInfo] = {}
        submodules: dict[str, str] = {}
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
                    submodules[path] = oid
                elif not size.isdigit():
                    raise GitError(f"object {oid} is missing from the mirror")
                elif mode in _MODES:
                    files[path] = BlobInfo(_MODES[mode], oid, int(size))
                else:
                    raise UnreadableTreeError(f"{path!r} has the unknown mode {mode}")
                if len(files) + len(submodules) > MAX_PATHS:
                    raise UnreadableTreeError(f"the repository has more than {MAX_PATHS} files")
        return _Listing(files, submodules)

    @property
    def submodules(self) -> tuple[str, ...]:
        """Paths of submodules. They are never fetched and are not part of `snapshot()`."""
        return tuple(self._listing.submodules)

    def gitlinks(self) -> Mapping[str, str]:
        """The submodules with the commit each one names."""
        return self._listing.submodules

    def oids(self) -> Mapping[str, str]:
        """SHA-256 of the content -> git's id of the blob, for every blob of this commit."""
        entries, files = self._snapshot.entries, self._listing.files
        return {entries[path].sha256: file.oid for path, file in files.items()}

    def file(self, path: str) -> BlobInfo | None:
        return self._listing.files.get(path)

    def text_blobs(self, oids: set[str]) -> set[str]:
        """Those of `oids` whose whole content is text: UTF-8 without a NUL."""
        return {oid for oid, chunks in self._contents(sorted(oids)) if _is_text(chunks)}

    @property
    def total_bytes(self) -> int:
        """What all files take when written out."""
        return sum(f.size for f in self._listing.files.values())

    def _contents(self, oids: list[str] | None = None) -> Iterator[tuple[str, Iterator[bytes]]]:
        """Every distinct blob (or `oids`), as chunks to be read before the next one is asked
        for."""
        if oids is None:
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

    def read_bytes(self, rel_path: str, max_bytes: int) -> bytes | None:
        """A regular file of at most `max_bytes`, or None."""
        file = self._listing.files.get(rel_path)
        if file is None or file.mode == "120000" or file.size > max_bytes:
            return None
        return git("cat-file", "blob", file.oid, git_dir=self._git_dir)

    def read_text(self, rel_path: str) -> str | None:
        data = self.read_bytes(rel_path, MAX_TEXT_BYTES)
        if data is None:
            return None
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


def _is_text(chunks: Iterator[bytes]) -> bool:
    """Reads all of `chunks`, whatever the answer: more blobs follow in the same stream."""
    decoder = codecs.getincrementaldecoder("utf-8")()
    text = True
    for chunk in chunks:
        if text:
            try:
                decoder.decode(chunk)
                text = b"\0" not in chunk
            except UnicodeDecodeError:
                text = False
    if text:
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            return False
    return text


def _ignore_lines(data: bytes) -> list[str]:
    """The lines of one `.gitignore`, for `sandbox/ignore.py`. One that is not UTF-8 is skipped,
    or, if it brings files back (`!`), brings back all of them: either leaves more in the diff."""
    lines = []
    for raw in data.removeprefix(codecs.BOM_UTF8).split(b"\n"):
        try:
            line = raw.removesuffix(b"\r").decode("utf-8")
        except UnicodeDecodeError:
            line = "!*" if raw.startswith(b"!") else ""
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _sync(folder: Path) -> None:
    """Put everything written to the filesystem of `folder` on the disk. git does not sync its
    loose objects, and doing it for each takes milliseconds a file; but a checkpoint in the
    database may name a snapshot, which must then survive a power cut."""
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "syncfs"):  # Linux only
        os.sync()
        return
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if libc.syncfs(fd) != 0:
            raise GitError(f"the mirror cannot be written: {os.strerror(ctypes.get_errno())}")
    finally:
        os.close(fd)


class HostMirror:
    """`Mirror`. `HostMirror.open` for a mirror that exists (resume)."""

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
        reader = self._readers.pop(commit, None)
        if reader is None:
            if self.resolve(commit) != commit:
                raise ValueError(f"not a commit id: {commit!r}")
            reader = GitTreeReader(self._path, commit)
        self._readers[commit] = reader  # the one used last is at the end
        for old in list(self._readers)[:-_KEPT_READERS]:
            del self._readers[old]
        return reader

    def read_tree(self, ref: str) -> Mapping[str, FileBlob]:
        return cast(Mapping[str, FileBlob], self.tree_reader(self.resolve(ref)).blobs())

    # -- what the workspace holds (§9.5)

    def artifact_rules(self, fixed_dirs: frozenset[str]) -> ArtifactRules:
        base = self.tree_reader(self._base_sha)
        fixed = (*_FIXED_PATTERNS, *_yarn_patterns(base.paths()))
        ignore = [("", line) for line in fixed]  # first: the repository may differ
        size = 0
        for path in sorted(base.paths()):
            folder, _, name = path.rpartition("/")
            file = base.file(path)
            if name != ".gitignore" or file is None:
                continue
            size += file.size
            if size <= MAX_IGNORE_BYTES:
                # git does not follow a linked one, and neither does `read_bytes`.
                lines = _ignore_lines(base.read_bytes(path, MAX_IGNORE_BYTES) or b"")
                ignore += [(folder, line) for line in lines]
            if size > MAX_IGNORE_BYTES or len(ignore) > MAX_IGNORE_LINES:
                raise UnreadableTreeError("the repository's .gitignore files are too large")
        return ArtifactRules(gitignore=tuple(ignore), fixed_dirs=fixed_dirs, tracked=base.paths())

    def snapshot(self, ref: str, ws: Workspace, rules: ArtifactRules) -> SnapshotInfo:
        phase_rank(ref)  # only a snapshot ref: never the base commit's
        tree = ws.walk_tree(rules)
        links = self.tree_reader(self._base_sha).gitlinks()
        for path in tree.entries:
            parts = path.split("/")
            inside = next(
                (p for i in range(len(parts)) if (p := "/".join(parts[: i + 1])) in links), None
            )
            if inside is not None:
                raise SnapshotError(f"{path!r} is in the submodule {inside!r}, which is not ours")
        oids = self._store(ws, tree)
        entries: list[tuple[str, str, str]] = [
            (e.mode, oids[e.sha256], path) for path, e in tree.entries.items()
        ]
        entries += [(_SUBMODULE, oid, path) for path, oid in links.items()]
        commit = self._commit(self._tree(entries), self._base_sha, f"mpilot snapshot {ref}")
        made = self.tree_reader(commit)
        try:
            same = made.snapshot() == tree and made.gitlinks() == links
        except UnreadableTreeError as exc:  # the user's repository was fine: not their error
            del self._readers[commit]  # `_store` asks all of them
            raise SnapshotError(f"the workspace cannot be recorded: {exc}") from exc
        if not same:
            odd = {p for p, e in tree.entries.items() if made.snapshot().entries.get(p) != e}
            raise SnapshotError(f"git does not take these files as they are: {sorted(odd)[:5]}")
        _sync(self._path)  # first the objects, so that the name never stands for nothing
        git("update-ref", ref, commit, git_dir=self._path)
        _sync(self._path)
        return SnapshotInfo(ref=ref, commit=commit, tree_digest=tree.digest())

    def _store(self, ws: Workspace, tree: TreeSnapshot) -> dict[str, str]:
        """Write the contents the mirror does not have yet. Returns SHA-256 -> blob id."""
        oids: dict[str, str] = {}
        for reader in [self.tree_reader(self._base_sha), *self._readers.values()]:
            oids.update(reader.oids())
        new = {e.sha256: path for path, e in tree.entries.items() if e.sha256 not in oids}
        batch: list[tuple[str, bytes]] = []
        size = 0
        for sha256, path in sorted(new.items(), key=lambda item: item[1]):
            try:
                data = ws.read_blob(path, max_bytes=MAX_BLOB_BYTES).data
            except PathEscapeError as exc:
                raise SnapshotError(f"the workspace cannot be recorded: {exc}") from exc
            if hashlib.sha256(data).hexdigest() != sha256:
                raise SnapshotError(f"{path!r} changed while it was read")
            batch.append((sha256, data))
            size += len(data)
            if len(batch) >= _BATCH_FILES or size >= _BATCH_BYTES:
                oids.update(self._write_blobs(batch))
                batch, size = [], 0
        oids.update(self._write_blobs(batch))
        return oids

    def _write_blobs(self, blobs: Sequence[tuple[str, bytes]]) -> dict[str, str]:
        if not blobs:
            return {}
        with tempfile.TemporaryDirectory(prefix="mpilot-blobs-") as name:
            files = [Path(name) / str(i) for i in range(len(blobs))]
            for file, (_, data) in zip(files, blobs, strict=True):
                file.write_bytes(data)
            out = git(
                "hash-object",
                "-w",
                "--no-filters",
                "--stdin-paths",
                git_dir=self._path,
                stdin="".join(f"{file}\n" for file in files).encode(),
                timeout_s=READ_TIMEOUT_S,
            )
        ids = out.decode("ascii").split()
        return {sha256: oid for (sha256, _), oid in zip(blobs, ids, strict=True)}

    def _tree(self, entries: Sequence[tuple[str, str, str]]) -> str:
        """Write the tree of (mode, id, path) entries."""
        listing = "".join(f"{mode} {oid}\t{path}\0" for mode, oid, path in entries)
        with tempfile.TemporaryDirectory(prefix="mpilot-index-") as name:
            env = {"GIT_INDEX_FILE": f"{name}/index"}
            args = ("update-index", "-z", "--index-info")
            git(*args, git_dir=self._path, env=env, stdin=listing.encode())
            out = git("write-tree", git_dir=self._path, env=env)
        return out.decode("ascii").strip()

    def _commit(self, tree: str, parent: str, message: str, date: str | None = None) -> str:
        env = {
            f"GIT_{who}_{what}": value
            for who in ("AUTHOR", "COMMITTER")
            for what, value in (("NAME", _NAME), ("EMAIL", _EMAIL), ("DATE", date))
            if value is not None
        }
        args = ("commit-tree", tree, "-p", parent, "-m", message)
        return git(*args, git_dir=self._path, env=env).decode("ascii").strip()

    # -- what changed

    def diff(self, base: str, target: str) -> WorkspaceDiff:
        old, new = self.tree_reader(base), self.tree_reader(target)
        was, now = old.snapshot().entries, new.snapshot().entries
        changed = sorted(p for p in was.keys() | now.keys() if was.get(p) != now.get(p))
        hunks = self._hunks(base, target) if changed else {}
        pairs = {p: (old.file(p), new.file(p)) for p in changed}
        text = old.text_blobs({f.oid for f, _ in pairs.values() if f}) | new.text_blobs(
            {f.oid for _, f in pairs.values() if f}
        )
        files = [
            _change(path, was.get(path), now.get(path), *pairs[path], text, hunks)
            for path in changed
        ]
        digest = new.snapshot().digest()
        return WorkspaceDiff(base=base, target=target, target_digest=digest, files=files)

    def _hunks(self, base: str, target: str) -> Hunks:
        # The repository's own `.gitattributes` may switch the hunks of a file off (`-diff`).
        # git reads them from HEAD if the mirror has one; this file goes before all others.
        info = self._path / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* !diff\n")
        with git_stream(
            "diff-tree",
            "-r",
            "-p",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--full-index",
            "--unified=3",
            base,
            target,
            git_dir=self._path,
            timeout_s=READ_TIMEOUT_S,
        ) as out:
            return read_hunks(out)

    # -- the commits of the pull request

    def build_phase_commits(self, refs: Sequence[str]) -> str:
        check_phase_refs(refs)
        head = self._base_sha
        tree = self._show(head, "%T")
        for ref in refs:
            # Dated as its snapshot is, so that building the commits again gives the same ones.
            snapshot = self.resolve(ref)
            next_tree, date = self._show(snapshot, "%T"), self._show(snapshot, "%ct")
            if next_tree != tree:
                head = self._commit(next_tree, head, _MESSAGES[phase_rank(ref)], f"@{date} +0000")
                tree = next_tree
        _sync(self._path)
        return head

    def _show(self, commit: str, what: str) -> str:
        args = ("log", "-1", "--no-show-signature", f"--format={what}", commit)
        return git(*args, git_dir=self._path).decode("ascii").strip()


def _change(
    path: str,
    old: TreeEntry | None,
    new: TreeEntry | None,
    old_file: BlobInfo | None,
    new_file: BlobInfo | None,
    text: set[str],
    hunks: Hunks,
) -> FileChange:
    kind = (
        ChangeKind.ADDED
        if old is None
        else ChangeKind.DELETED
        if new is None
        else ChangeKind.MODIFIED
    )
    binary = any(file is not None and file.oid not in text for file in (old_file, new_file))
    found = []
    if not binary and (old_file and old_file.oid) != (new_file and new_file.oid):
        pairs = [(old_file, new_file)]
        if old and new and "120000" in (old.mode, new.mode) and old.mode != new.mode:
            pairs = [(old_file, None), (None, new_file)]  # a link and a file: two parts
        for a, b in pairs:
            none = "0" * len((a or b or BlobInfo("100644", "", 0)).oid)
            part = hunks.get((a.oid if a else none, b.oid if b else none), [])
            if not part and any(file is not None and file.size for file in (a, b)):
                # A check that reads hunks would take this for no change.
                raise GitError(f"git shows no lines for the change of {path!r}")
            found += part
    return FileChange(path=path, kind=kind, old=old, new=new, hunks=found, binary=binary)
