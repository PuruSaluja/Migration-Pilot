"""`.gitignore` matching (`sandbox/ignore.py`), against what real git does."""

from __future__ import annotations

import random
import time
from pathlib import Path

import pytest
from git_repos import git

from mpilot.models.artifacts import ArtifactRules
from mpilot.sandbox.ignore import IgnoreFile
from mpilot.sandbox.workspace import HostWorkspace

FILES = (
    *("a", "b.py", "foo/a", "foo/b.py", "foo/bar/a", "foo/bar/b.py", "bar/foo/a", "bar/a/b"),
    *("d/a", "d/b", "d-/x", "da", "db", "a b", "foo.py", "foo.py ", "x[a]", "#a", "!a", "B"),
    *("_a", "-", "9", ".a", "d.a", "foo/d/a/b", "\u00e9"),
)
PIECES = (
    *("a", "b", "foo", "bar", "d", "*", "**", "?", "/", "/", "/", "**/", "/**", ".py", "*.py"),
    *("[!a]", "[^b]", "[ab]", "[a-c]", "[z-a]", "[+-9]", "[[:alpha:]]", "[]a]", "[-a]", "[a-]"),
    *("[\\]a]", "\\", "\\a", "\\*", "\\ ", " ", "\t", "\f", "\u00a0", ".", "-", "_", "[", "]", "#"),
)


def both(root: Path, ignore_files: dict[str, str]) -> tuple[set[str], set[str]]:
    """What git shows and what the walk shows, with `FILES` next to each `.gitignore`."""
    for folder, text in ignore_files.items():
        for file in FILES:
            (root / folder / file).parent.mkdir(parents=True, exist_ok=True)
            (root / folder / file).write_text("x")
        (root / folder / ".gitignore").write_text(text)
    git(root, "init", "-q")
    out = git(root, "ls-files", "-z", "-o", "--exclude-standard")
    rules = tuple(
        (folder, line) for folder, text in ignore_files.items() for line in text.split("\n")
    )
    walked = HostWorkspace(root).walk_tree(ArtifactRules(gitignore=rules)).entries
    return set(out.split("\0")) - {""}, set(walked)


@pytest.mark.parametrize("seed", range(3))
def test_random_lines_never_hide_what_git_shows(tmp_path: Path, seed: int) -> None:
    rand = random.Random(seed)  # noqa: S311  (the same lines every time)
    files = {}
    for i in range(200):
        lines = [
            "".join(rand.choices(PIECES, k=rand.randint(1, 5))) for _ in range(rand.randint(1, 3))
        ]
        lines = ["!" + line if rand.random() < 0.3 else line for line in lines]
        files[f"n{i}"] = "\n".join([rand.choice(["", "*", "*.py", "foo/", "/*", "*\n!*/"]), *lines])
    shown, walked = both(tmp_path, files)
    assert shown - walked == set()
    differ = {path.split("/")[0] for path in walked - shown}
    assert len(differ) < 40  # the lines that are skipped on purpose


@pytest.mark.parametrize(
    "text",
    [
        "*\n!*/\n!*.py",  # only Python files, in any folder
        "/*\n!/foo/\n/foo/*\n!/foo/bar/",
        "foo/\n!foo/a",  # a file in a folder that is left out cannot come back
        "foo/**\n!foo/bar/",
        "foo/**/a",
        "**/a",
        "a/**/",
        "foo/**/",
        "foo.py\t",
        "foo.py  ",
        "foo.py\\ ",
        "foo.py\\\\ ",
        "d[!a]",
        "foo[+-9]a",
        "[!a-c]",
        "[]a]",
        "[z-a]",
        "[!z-a]",
        "[a-c-e]",
        "\\#a\n\\!a",
        "x\\[a\\]",
        "?",
        "??",
        "/",
        "//",
        "!",
        "foo//a",
        "foo/bar",
        "/a",
        "d*",
        "*a*",
        "**",
        "*\n!d",
    ],
)
def test_the_walk_shows_what_git_shows(tmp_path: Path, text: str) -> None:
    shown, walked = both(tmp_path, {"n": text})
    assert walked == shown


@pytest.mark.parametrize("line", ["[[:alpha:]]", "[a", "a\\", "foo**/bar", "a\0"])
def test_a_line_that_is_not_understood_leaves_more_in_the_diff(line: str) -> None:
    assert IgnoreFile([line]).check("a", is_dir=False) is None
    assert IgnoreFile(["*", "!" + line]).check("a", is_dir=False) is False


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("*a" * 60 + "b", "a" * 250),
        ("a/" + "*?" * 60 + "b", "a/" + "a" * 250),
        ("**/a/" * 30 + "b", "/".join("a" * 120)),
        ("[!a]" * 1000, "a"),
        ("[ -~]" * 800, "a"),
        ("[!a]" * 250_000, "a"),
        ("**/" * 300_000 + "b", "a"),
    ],
)
def test_no_line_takes_long(line: str, path: str) -> None:
    begin = time.monotonic()
    assert IgnoreFile([line]).check(path, is_dir=False) is None
    assert time.monotonic() - begin < 1
