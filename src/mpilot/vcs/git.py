"""Host git, held down (SPEC §9.5; A2). The only module that starts git.

The host's git reads repositories other people made, so every call is locked the same way:

- No configuration but ours: system and global config off, an empty temporary `HOME`, no
  system attributes, no templates. Hooks, fsmonitor, credential helpers, commit graphs and
  automatic maintenance are off.
- No network and no local transport unless the call names it (`transport=`), and then only
  that one. A repository can therefore not send git to another URL, or to a command (`ext::`).
- Nothing is fetched lazily, no replace refs, no prompt for a password, and no credentials.
- The repository is always named with `--git-dir`: git never searches for one, and never runs
  with its working directory in a workspace, a mirror or the user's folder.
- Every call has a timeout, and none checks files out, so filters (LFS) never run.

git runs only in repositories the host made (the mirror, and intake's staging repository):
a repository's own `.git/config` can name commands to run, so git never opens one.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from functools import cache
from pathlib import Path
from typing import IO, Final, Literal

from mpilot.core import spawn
from mpilot.core.errors import MpilotError

#: `GIT_CONFIG_GLOBAL` needs 2.32; 2.39 is the oldest one supported distributions still patch.
MIN_GIT: Final = (2, 39)
TIMEOUT_S: Final = 60.0

Transport = Literal["https", "file"]

_VERSION = re.compile(r"git version (\d+)\.(\d+)")
_OPTIONS: Final = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.attributesFile=/dev/null",
    "core.excludesFile=/dev/null",
    "core.commitGraph=false",
    "credential.helper=",
    "gc.auto=0",
    "maintenance.auto=false",
    "http.followRedirects=false",
    # Names some other system would read as `.git` never enter a tree we write.
    "core.protectHFS=true",
    "core.protectNTFS=true",
)
_MAX_MESSAGE: Final = 500


class GitError(MpilotError):
    """A git command failed. `stderr` is its message (English, cut short)."""

    def __init__(
        self, what: str, *, stderr: str = "", timed_out: bool = False, stopped: bool = False
    ) -> None:
        super().__init__(f"{what}: {stderr}" if stderr else what)
        self.stderr = stderr
        self.timed_out = timed_out
        self.stopped = stopped


@cache
def _git() -> str:
    """The absolute path of a new enough git."""
    found = shutil.which("git")
    if found is None:
        raise GitError("git is not installed")
    path = os.path.abspath(found)
    result = spawn.run([path, "--version"], env={"LC_ALL": "C"}, timeout_s=TIMEOUT_S)
    text = result.stdout.decode("utf-8", "replace").strip()
    check_version(text)
    return path


def check_version(text: str) -> None:
    """Refuse a git older than `MIN_GIT`, given what `git --version` printed."""
    m = _VERSION.match(text)
    if m is None or (int(m[1]), int(m[2])) < MIN_GIT:
        wanted = ".".join(map(str, MIN_GIT))
        raise GitError(f"git {wanted} or newer is needed, found {text[:80]!r}")


def git_env(home: Path, transport: Transport | None) -> dict[str, str]:
    """The whole environment of a git child."""
    return {
        "PATH": f"{os.path.dirname(_git())}:/usr/bin:/bin",
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TEMPLATE_DIR": "",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": transport or "",  # set but empty: none
        "GIT_PROTOCOL_FROM_USER": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LFS_SKIP_SMUDGE": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def _argv(args: Sequence[str], git_dir: Path | None) -> list[str]:
    argv = [_git()]
    for option in _OPTIONS:
        argv += ["-c", option]
    if git_dir is not None:
        if not git_dir.is_absolute():
            raise ValueError(f"the git directory must be absolute, got {git_dir}")
        argv.append(f"--git-dir={git_dir}")
    return [*argv, *args]


@contextlib.contextmanager
def _home() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="mpilot-git-") as name:
        yield Path(name)


#: The only variables a call may add: the index it writes, and who made a commit and when.
_EXTRA_ENV: Final = frozenset(
    {"GIT_INDEX_FILE"}
    | {f"GIT_{who}_{what}" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL", "DATE")}
)


def git(
    *args: str,
    git_dir: Path | None = None,
    transport: Transport | None = None,
    timeout_s: float = TIMEOUT_S,
    should_stop: Callable[[], bool] | None = None,
    stdin: bytes | None = None,
    env: Mapping[str, str] | None = None,
) -> bytes:
    """Run one git command and return its stdout. Raises `GitError` if it fails."""
    extra = dict(env or {})
    if not extra.keys() <= _EXTRA_ENV:
        raise ValueError(f"not a variable git may be given: {sorted(extra.keys() - _EXTRA_ENV)}")
    argv = _argv(args, git_dir)
    with _home() as home:
        result = spawn.run(
            argv,
            env={**extra, **git_env(home, transport)},
            cwd=home,
            input_bytes=stdin,
            timeout_s=timeout_s,
            should_stop=should_stop,
        )
    if result.returncode != 0 or result.timed_out or result.stopped:
        what = f"git {args[0]}"
        if result.timed_out:
            what += f" timed out after {timeout_s:g} s"
        elif result.stopped:
            what += " was stopped"
        else:
            what += f" failed ({result.returncode})"
        raise GitError(
            what,
            stderr=result.stderr.decode("utf-8", "replace").strip()[-_MAX_MESSAGE:],
            timed_out=result.timed_out,
            stopped=result.stopped,
        )
    return result.stdout


@contextlib.contextmanager
def git_stream(
    *args: str,
    git_dir: Path,
    stdin_lines: Sequence[str] | None = None,
    timeout_s: float = TIMEOUT_S,
) -> Iterator[IO[bytes]]:
    """Run one git command and yield its stdout, which the caller reads to the end. Raises
    `GitError` afterwards if the command failed: what was read may then be incomplete."""
    argv = _argv(args, git_dir)
    with _home() as home, open(home / "stdin", "w+b") as stdin:
        # A file, not a pipe: git and the caller can then never wait for each other.
        stdin.writelines(line.encode() + b"\n" for line in stdin_lines or ())
        stdin.seek(0)
        try:
            with spawn.stream(
                argv, env=git_env(home, None), cwd=home, stdin=stdin, timeout_s=timeout_s
            ) as out:
                yield out
        except spawn.SpawnError as exc:
            raise GitError(f"git {args[0]}: {exc}") from exc


def init_bare(path: Path, *, object_format: Literal["sha1", "sha256"] = "sha1") -> None:
    """A new, empty bare repository: no templates, so no hooks and no `info/` files."""
    git(
        "init",
        "--quiet",
        "--bare",
        "--template=",
        "--initial-branch=main",
        f"--object-format={object_format}",
        str(path),
    )
