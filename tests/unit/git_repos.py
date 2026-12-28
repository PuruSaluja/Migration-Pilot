"""Real git repositories for tests, made with the machine's git and none of its settings."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

GIT = shutil.which("git") or "/usr/bin/git"


def env(home: Path | None = None, **extra: str) -> dict[str, str]:
    """No user or system settings, unless `home` has a `.gitconfig`."""
    who = {
        f"GIT_{role}_{key}": value
        for role in ("AUTHOR", "COMMITTER")
        for key, value in (("NAME", "t"), ("EMAIL", "t@example.com"))
    }
    settings = {"HOME": str(home)} if home else {"GIT_CONFIG_GLOBAL": "/dev/null"}
    return {
        "PATH": os.environ["PATH"],
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        **who,
        **settings,
        **extra,
    }


def git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    done = subprocess.run(  # noqa: S603  (fixed argv, test only)
        [GIT, "-C", str(repo), "-c", "protocol.file.allow=always", *args],
        env=env(),
        input=stdin,
        capture_output=True,
        check=True,
    )
    return done.stdout.decode().strip()


def commit(repo: Path, files: dict[str, str | bytes], message: str = "c") -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def make_repo(path: Path, *init_args: str) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main", *init_args)
    return path


def object_id(repo: Path, kind: str, data: bytes) -> str:
    """Write a raw object, valid or not."""
    args = ("hash-object", "-w", "--literally", "-t", kind, "--stdin")
    return git(repo, *args, stdin=data)


def raw_commit(repo: Path, entries: list[tuple[str, bytes, str]]) -> str:
    """A commit whose tree has exactly these (mode, name, object id) entries, on `main`."""
    data = b"".join(m.encode() + b" " + n + b"\0" + bytes.fromhex(o) for m, n, o in entries)
    return commit_tree(repo, object_id(repo, "tree", data))


def commit_tree(repo: Path, tree: str) -> str:
    text = (
        f"tree {tree}\nauthor t <t@example.com> 0 +0000\ncommitter t <t@example.com> 0 +0000\n\nx\n"
    )
    made = object_id(repo, "commit", text.encode())
    git(repo, "update-ref", "refs/heads/main", made)
    return made
