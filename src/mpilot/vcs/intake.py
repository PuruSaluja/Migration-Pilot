"""Intake (SPEC FR-2, §9.5; A2, D8): a GitHub URL or a local folder becomes the run's mirror.

The repository is untrusted, and so is a local folder's `.git`: its `config` can name commands
git would run, its hooks are programs, and its objects may be anything.

- **GitHub:** the size is asked before cloning; then a shallow fetch over https, without
  credentials, straight into an empty bare repository.
- **Local folder:** git never opens the folder. Its refs are copied (as data, links refused)
  into a staging repository the host makes, which borrows the folder's objects; the mirror is
  fetched from there. The folder's config, hooks, attributes, replace refs and working tree are
  never read by git. Only commits count: uncommitted changes are not part of the run.

Both ways one commit arrives with at most `clone_depth` commits of history, under
`refs/mpilot/base`: no other branch, no tags. Nothing is checked out and submodules are not
fetched, so no hook, filter (LFS) or submodule command has anything to run on. The size is
watched during the fetch and checked again after it, both packed and as files (a small pack can
unfold into a huge tree). The mirror appears under its final name only once all of it holds.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from mpilot.config import IntakeSettings
from mpilot.core.errors import InputError, MpilotError
from mpilot.knowledge.fetch import Fetcher
from mpilot.vcs.base import RepoRef
from mpilot.vcs.git import GitError, Transport, git, init_bare
from mpilot.vcs.github import fetch_repo_info
from mpilot.vcs.mirror import BASE_REF, HostMirror

FETCH_TIMEOUT_S: Final = 1800.0
_MB: Final = 1024 * 1024
_MAX_REF_FILES: Final = 100_000
_MAX_REF_FILE_BYTES: Final = 64 * _MB  # HEAD, packed-refs, shallow, config
_MAX_LOOSE_REF_BYTES: Final = 4096  # one id, or one `ref: ` line
_MAX_GITATTRIBUTES: Final = 50

_GITHUB_URL = re.compile(
    r"(?:https://(?:www\.)?github\.com/|git@github\.com:)([^/\s]+)/([^/\s]+?)(?:\.git)?/?",
    re.IGNORECASE,
)
#: What `git check-ref-format` forbids, plus a leading dash or plus.
_BAD_REF = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|$)|^[-+./]|[./]$|^@$")
_FULL_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_SYMREF = re.compile(r"ref: refs/heads/(.+)")


class IntakeError(MpilotError):
    """The repository could not be fetched (network, a damaged repository, a cancelled run)."""


class RepoTooLargeError(InputError):
    """Over `intake.max_repo_mb` (FR-2; exit 2)."""


@dataclass(frozen=True)
class IntakeResult:
    mirror: HostMirror
    repo: RepoRef | None  # None for a local folder
    default_branch: str | None  # None for a local folder with a detached HEAD
    warnings: tuple[str, ...] = ()

    @property
    def base_sha(self) -> str:
        return self.mirror.base_sha


def parse_repo(text: str) -> RepoRef | Path:
    """`https://github.com/<owner>/<name>` (or `git@github.com:...`, read over https all the
    same) or a local path. Anything else that looks like a URL is refused, without repeating
    it: it may hold a password."""
    if match := _GITHUB_URL.fullmatch(text):
        try:
            return RepoRef(owner=match[1], name=match[2])
        except ValueError:
            raise InputError("the GitHub URL does not name a repository") from None
    if not text or "\0" in text:
        raise InputError("--repo is empty or not a path")
    if "://" in text or re.match(r"[^/]*@[^/]*:", text) or text.lower().startswith("github.com/"):
        raise InputError("--repo takes https://github.com/<owner>/<name> or a local path")
    return Path(text)


def _check_ref(ref: str) -> str:
    if not ref or len(ref) > 250 or _BAD_REF.search(ref):
        raise InputError(f"{ref!r} is not a branch, tag or commit")
    return ref


def _dir_bytes(path: Path) -> int:
    """File lengths under `path`; links are counted as links, vanished files not at all."""
    total = 0
    for folder, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(folder, name)).st_size
            except FileNotFoundError:
                continue
    return total


def _too_large(what: str, max_mb: int) -> RepoTooLargeError:
    return RepoTooLargeError(f"{what} is over the {max_mb} MB limit (intake.max_repo_mb)")


async def intake(
    repo: str,
    run_dir: Path,
    *,
    ref: str | None = None,
    settings: IntakeSettings | None = None,
    fetcher: Fetcher | None = None,
) -> IntakeResult:
    """Make `run_dir/mirror` from `repo` at `ref` (a branch, a tag, a full commit id; default:
    the repository's HEAD). `InputError` (exit 2) for a repository or ref that does not exist
    or is refused, `IntakeError`/`GitHubError` for one that could not be fetched. On failure or
    cancellation nothing is left behind."""
    settings = settings or IntakeSettings()
    wanted = _check_ref(ref) if ref is not None else "HEAD"
    source = parse_repo(repo)
    stop = threading.Event()
    job: Callable[[], IntakeResult]
    if isinstance(source, RepoRef):
        info = await fetch_repo_info(source, fetcher)
        if info.size_kb > settings.max_repo_mb * 1024:
            raise _too_large(f"{source.slug} ({info.size_kb // 1024} MB)", settings.max_repo_mb)
        owner, _, name = (info.full_name or source.slug).partition("/")
        current = RepoRef(owner=owner, name=name)
        branch = info.default_branch

        def job() -> IntakeResult:
            return _from_github(source, current, branch, run_dir, wanted, settings, stop)
    else:
        folder = source

        def job() -> IntakeResult:
            return _from_folder(folder, run_dir, wanted, settings, stop)

    # Shielded: a cancelled caller waits until the worker has stopped git and cleaned up.
    task = asyncio.ensure_future(asyncio.to_thread(job))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        stop.set()
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # seen: the cancellation is what is reported
        raise


def _from_github(
    asked: RepoRef,
    repo: RepoRef,
    branch: str,
    run_dir: Path,
    ref: str,
    settings: IntakeSettings,
    stop: threading.Event,
) -> IntakeResult:
    warnings = []
    if repo.slug.casefold() != asked.slug.casefold():
        warnings.append(f"{asked.slug} is now called {repo.slug}")
    with _workdir(run_dir) as work:
        mirror, notes = _build(work, run_dir, _github_url(repo), "https", ref, settings, stop)
    return IntakeResult(mirror, repo, branch, (*warnings, *notes))


def _github_url(repo: RepoRef) -> str:
    return f"https://github.com/{repo.slug}.git"


def _from_folder(
    folder: Path, run_dir: Path, ref: str, settings: IntakeSettings, stop: threading.Event
) -> IntakeResult:
    git_dir = _git_dir_of(folder)
    if _dir_bytes(git_dir / "objects") > settings.max_repo_mb * _MB:
        raise _too_large(f"the history of {folder}", settings.max_repo_mb)
    with _workdir(run_dir) as work:
        staging = work / "source"
        object_format, branch = _stage(git_dir, staging)
        mirror, notes = _build(
            work, run_dir, staging.as_uri(), "file", ref, settings, stop, object_format
        )
    note = f"using commit {mirror.base_sha[:12]} of {folder}: uncommitted changes are not included"
    return IntakeResult(mirror, None, branch, (note, *notes))


class _workdir:  # noqa: N801  (used as a function)
    """A private folder in the run's, on the same filesystem so the mirror can be renamed out."""

    def __init__(self, run_dir: Path) -> None:
        self._run_dir = run_dir

    def __enter__(self) -> Path:
        self._run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.path.lexists(self._run_dir / "mirror"):
            raise IntakeError(f"{self._run_dir} already has a mirror")
        self._work = Path(tempfile.mkdtemp(prefix=".intake-", dir=self._run_dir.absolute()))
        return self._work

    def __exit__(self, *exc: object) -> None:
        shutil.rmtree(self._work, ignore_errors=True)


# ---------------------------------------------------------------- the mirror


def _build(
    work: Path,
    run_dir: Path,
    url: str,
    transport: Transport,
    ref: str,
    settings: IntakeSettings,
    stop: threading.Event,
    object_format: Literal["sha1", "sha256"] = "sha1",
) -> tuple[HostMirror, list[str]]:
    path = work / "mirror"
    init_bare(path, object_format=object_format)
    limit = settings.max_repo_mb * _MB
    too_large = _too_large("the repository", settings.max_repo_mb)

    def should_stop() -> bool:
        return stop.is_set() or _dir_bytes(path) > limit

    try:
        git(
            "fetch",
            "--quiet",
            f"--depth={settings.clone_depth}",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--no-auto-maintenance",
            url,
            f"+{ref}:{BASE_REF}",
            git_dir=path,
            transport=transport,
            timeout_s=FETCH_TIMEOUT_S,
            should_stop=should_stop,
        )
    except GitError as exc:
        if exc.stopped and not stop.is_set():
            raise too_large from None
        if "couldn't find remote ref" in exc.stderr or "not our ref" in exc.stderr:
            hint = "" if _FULL_SHA.fullmatch(ref) else " (a commit needs its full id)"
            raise InputError(f"the repository has no {ref!r}{hint}") from None
        raise IntakeError(f"cannot fetch the repository: {exc}") from exc
    if _dir_bytes(path) > limit:
        raise too_large
    try:
        out = git("rev-parse", "--verify", "--quiet", f"{BASE_REF}^{{commit}}", git_dir=path)
    except GitError:
        raise InputError(f"{ref!r} is not a commit") from None
    base_sha = out.decode("ascii").strip()
    git("update-ref", BASE_REF, base_sha, git_dir=path)  # a tag object: the commit it names
    notes = _inspect(HostMirror(path, base_sha), limit, too_large)
    if stop.is_set():
        raise IntakeError("cancelled")
    final = run_dir.absolute() / "mirror"
    path.rename(final)
    return HostMirror(final, base_sha), notes


def _inspect(mirror: HostMirror, limit: int, too_large: RepoTooLargeError) -> list[str]:
    """Refuse a base tree no workspace can hold; name what will be missing from it."""
    try:
        tree = mirror.tree_reader(mirror.base_sha)
        if tree.total_bytes > limit:
            raise too_large
        notes = []
        if tree.submodules:
            shown = ", ".join(tree.submodules[:5])
            notes.append(f"submodules are not fetched, their folders stay empty: {shown}")
        attributes = sorted(p for p in tree.paths() if p.rsplit("/", 1)[-1] == ".gitattributes")
        if any("filter=lfs" in (tree.read_text(p) or "") for p in attributes[:_MAX_GITATTRIBUTES]):
            notes.append("Git LFS files are not downloaded: they stay pointer files")
    except GitError as exc:
        raise IntakeError(f"cannot read the repository's files: {exc}") from exc
    return notes


# ---------------------------------------------------------------- a local folder's .git, as data


def _git_dir_of(folder: Path) -> Path:
    folder = folder.expanduser().absolute()
    if not folder.is_dir():
        raise InputError(f"{folder} is not a directory")
    git_dir = folder / ".git"
    try:
        mode = os.lstat(git_dir).st_mode
    except FileNotFoundError:
        raise InputError(f"{folder} is not the top folder of a git repository") from None
    if not stat.S_ISDIR(mode):
        raise InputError(
            f"{git_dir} is a link or a file (a linked worktree or a submodule); "
            "give the main checkout"
        )
    if not stat.S_ISDIR(_lmode(git_dir / "objects")) or not stat.S_ISREG(_lmode(git_dir / "HEAD")):
        raise InputError(f"{git_dir} is not a complete git repository")
    if "\n" in str(git_dir):
        raise InputError("the path contains a line break")
    return git_dir


def _lmode(path: Path) -> int:
    try:
        return os.lstat(path).st_mode
    except FileNotFoundError:
        return 0


def _copy_file(source: Path, dest: Path, max_bytes: int) -> None:
    """A regular file's bytes; a link, FIFO or oversized file is refused."""
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with open(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise InputError(f"{source} is not a regular file")
        data = file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise InputError(f"{source} is too large")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def _refuse_link(path: Path) -> None:
    if stat.S_ISLNK(_lmode(path)):
        raise InputError(f"{path} is a link")


def _stage(git_dir: Path, staging: Path) -> tuple[Literal["sha1", "sha256"], str | None]:
    """A repository of our own with the folder's refs and, borrowed, its objects. Returns the
    object format and the branch HEAD is on."""
    object_format = _object_format(git_dir)
    init_bare(staging, object_format=object_format)
    try:
        _copy_file(git_dir / "HEAD", staging / "HEAD", _MAX_REF_FILE_BYTES)
        for name in ("packed-refs", "shallow"):
            if os.path.lexists(git_dir / name):
                _copy_file(git_dir / name, staging / name, _MAX_REF_FILE_BYTES)
        count = 0
        # `os.walk` would follow a `refs` that is itself a link, to anywhere on the disk.
        _refuse_link(git_dir / "refs")
        for folder, dirs, files in os.walk(git_dir / "refs"):
            relative = Path(folder).relative_to(git_dir)
            if relative == Path("refs"):
                dirs[:] = [d for d in dirs if d != "replace"]
            for name in dirs:
                _refuse_link(Path(folder) / name)
            for name in files:
                count += 1
                if count > _MAX_REF_FILES:
                    raise InputError(f"{git_dir} has more than {_MAX_REF_FILES} loose refs")
                _copy_file(Path(folder) / name, staging / relative / name, _MAX_LOOSE_REF_BYTES)
    except OSError as exc:
        raise InputError(f"cannot read {git_dir}: {exc.strerror or exc}") from exc
    info = staging / "objects" / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_bytes(os.fsencode(git_dir / "objects") + b"\n")
    head = (staging / "HEAD").read_text("utf-8", "replace").strip()
    match = _SYMREF.fullmatch(head)
    return object_format, match[1] if match else None


def _object_format(git_dir: Path) -> Literal["sha1", "sha256"]:
    """From the folder's config, copied and then parsed as a plain file: naming a file with
    `--file` applies none of its settings, and `--no-includes` keeps it to that one file."""
    if not os.path.lexists(git_dir / "config"):
        return "sha1"
    with tempfile.TemporaryDirectory(prefix="mpilot-git-") as name:
        config = Path(name) / "config"
        try:
            _copy_file(git_dir / "config", config, _MAX_REF_FILE_BYTES)
        except OSError as exc:
            raise InputError(f"cannot read {git_dir}/config: {exc.strerror or exc}") from exc

        def value(key: str) -> str:
            command = ("config", f"--file={config}", "--no-includes", "--default=", "--get", key)
            return git(*command).decode("utf-8", "replace").strip().lower()

        try:
            storage, object_format = (
                value("extensions.refStorage"),
                value("extensions.objectFormat"),
            )
        except GitError as exc:
            raise InputError(f"{git_dir}/config cannot be read: {exc.stderr}") from None
    if storage not in ("", "files"):
        raise InputError(f"{git_dir} stores its refs as {storage!r}, which is not supported")
    if object_format == "sha256":
        return "sha256"
    if object_format in ("", "sha1"):
        return "sha1"
    raise InputError(f"{git_dir} uses the unknown object format {object_format!r}")
