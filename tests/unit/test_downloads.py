"""P2-22e (SPEC §9.3): packages that download something while they install are named, and get it if
the owner allows them. What really happens in containers is `test_downloads_docker.py`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from mpilot.config import SandboxSettings
from mpilot.core import spawn
from mpilot.detect.env import detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.base import ExecResult, FetchResult
from mpilot.testing.infra_doubles import BlobTree, FakeSandbox, MemoryWorkspace
from mpilot.verify import downloads as dl
from mpilot.verify.install import install

RELEASE = "https://github.com/o/r/releases/download/v1.0.0/tool-linux.tar.gz"
SHA = "a" * 64


def ask(url: str = RELEASE, name: str = "tool", **more: str) -> dl.Asked:
    return dl.Asked(**{"name": name, "version": "1.0.0", "method": "GET", "url": url, **more})


@pytest.mark.parametrize(
    "url",
    [
        RELEASE,
        "https://github.com/electron/electron/releases/download/v30.0.0/SHASUMS256.txt",
        "https://github.com/o/r/releases/download/pkg@1.2.3/a+b~c.node",
        "https://github.com/o/r/releases/download/pkg/v1.2.3/file.zip",
        "https://registry.npmjs.org/@esbuild/linux-x64/-/linux-x64-0.19.0.tgz",
        "https://registry.npmjs.org/esbuild/-/esbuild-0.19.0.tgz",
        "https://registry.yarnpkg.com/esbuild/-/esbuild-0.19.0.tgz",
    ],
)
def test_release_files_and_packages_may_be_downloaded(url: str) -> None:
    assert dl.may_be_downloaded(ask(url))


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/o/r/releases/download/v1/x",
        "https://github.com/o/r/releases/download/v1/x?secret=1",
        "https://github.com/o/r/releases/download/v1/x#secret",
        "https://github.com/o/r/releases/download/v1/x\n",
        "https://github.com:444/o/r/releases/download/v1/x",
        "https://me:pw@github.com/o/r/releases/download/v1/x",
        "https://github.com/o/r/releases/download/../../../x/y",
        "https://github.com/o/r/releases/download/v1/%2e%2e/x",
        "https://github.com/o/r/releases/download/a/b/c/d/e",
        "https://github.com/o/r/releases/download/v1/..",
        "https://github.com/o/r/releases/download/v1/.",
        "https://github.com/o/r/releases/download/v1/é",
        "https://github.com/o/r/archive/main.tar.gz",
        "https://github.com/login/oauth/authorize",
        "https://api.github.com/repos/o/r/releases",
        "https://registry.npmjs.org/esbuild",
        "https://registry.npmjs.org/-/v1/search",
        "https://github.com.evil.example/o/r/releases/download/v1/x",
        "https://nodejs.org/dist/v20.0.0/node-v20.0.0-headers.tar.gz",
        "https://github.com/o/r/releases/download/v1/" + "x" * 400,
    ],
)
def test_nothing_else_may(url: str) -> None:
    assert not dl.may_be_downloaded(ask(url))


def test_only_a_get_may() -> None:
    assert not dl.may_be_downloaded(ask(method="POST"))


def test_only_allowed_packages_and_a_limited_number() -> None:
    allowed = frozenset({"tool", "more"})
    notes = [ask(), ask(name="more"), ask(name="other"), ask(RELEASE + "2", name="other")]
    assert dl.wanted(notes, allowed, dl.NOTHING) == {RELEASE: ["more", "tool"]}
    assert dl.wanted(notes, frozenset(), dl.NOTHING) == {}
    many = [ask(f"{RELEASE}{n}") for n in range(50)]
    assert len(dl.wanted(many, allowed, dl.NOTHING)) == dl.MAX_FILES
    given = dl.Given({"a": {}, "b": {}}, {"c": "x", many[0].url: "x"})
    left = dl.wanted(many, allowed, given)
    assert len(left) == dl.MAX_FILES - 4
    assert many[0].url not in left  # it failed once


@pytest.mark.parametrize("name", ["electron", "@acme/tool", "JSONStream", "a.b_c~d-e"])
def test_names_the_owner_can_allow(name: str) -> None:
    assert SandboxSettings(allow_downloads=[name]).allow_downloads == [name]


@pytest.mark.parametrize("name", ["", "*", "@acme/*", "a b", "../x", "a/b", "tool@1.0.0", "x\n"])
def test_names_that_are_none(name: str) -> None:
    with pytest.raises(ValidationError):
        SandboxSettings(allow_downloads=[name])


def test_nothing_is_allowed_by_default() -> None:
    assert SandboxSettings().allow_downloads == []


def test_starting_over_removes_only_what_an_install_made(tmp_path: Path) -> None:
    ours = ["a/node_modules/x", "node_modules/y", ".yarn/install-state.gz", "it's/node_modules/z"]
    theirs = [
        "test/node_modules/x/node_modules/y",
        "odd [a]*\\ $(x)'/node_modules/x",
        ".yarn/unplugged/x/y.js",
        "src/not_node_modules/x",
    ]
    for name in [*ours, *theirs, "odd a/node_modules/x"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    code = dl.clean(theirs)
    assert code is not None
    done = spawn.run(
        ["/bin/sh", "-c", code], env={"PATH": "/usr/bin:/bin"}, cwd=tmp_path, timeout_s=30
    )
    assert (done.returncode, done.stderr) == (0, b"")
    left = {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()}
    assert left == set(theirs)


def test_a_repository_with_its_own_node_modules_cannot_start_over() -> None:
    assert dl.clean(["node_modules/x/index.js"]) is None
    assert dl.clean([".yarn/install-state.gz"]) is None
    assert dl.clean([".yarn/build-state.yml"]) is None
    assert dl.clean([f"{'é' * 60}{n}/node_modules/x" for n in range(400)]) is None  # in bytes
    assert dl.clean([f"{n:0200}/node_modules/x" for n in range(500)]) is None  # too long
    box = Box(installs=[(0, [ask()])], has={RELEASE: GOOD})
    got = installed(box, "tool", more={"node_modules/x/index.js": b""})
    assert "(allowed, but the install cannot start over" in got.stderr_tail
    assert (len(box.commands), box.orders) == (1, [])


# --- the install ---------------------------------------------------------------------------------


@dataclass
class Box(FakeSandbox):
    """Answers each install with an exit code and what it asked for, each download with `has`."""

    installs: list[tuple[int, list[Any]]] = field(default_factory=list)
    has: dict[str, Any] = field(default_factory=dict)
    commands: list[str] = field(default_factory=list)
    orders: list[dict[str, Any]] = field(default_factory=list)
    last: str = ""

    async def exec(self, argv: Sequence[str], **_: Any) -> ExecResult:
        code, out = 0, self.last
        if not argv[2].startswith("head "):
            self.commands.append(argv[2])
            code, asks = self.installs.pop(0)
            lines = [a if isinstance(a, str) else a.model_dump_json() for a in asks]
            self.last, out = "\n".join(lines), ""
        return ExecResult(
            exit_code=code, stdout_tail=out, stderr_tail="", duration_s=1, truncated=False
        )

    async def fetch(
        self,
        argv: Sequence[str],
        *,
        files: Mapping[str, FileBlob],
        hosts: frozenset[str],
        take: Sequence[str] = (),
        timeout_s: int,
    ) -> FetchResult:
        got = await super().fetch(argv, files=files, hosts=hosts, take=take, timeout_s=timeout_s)
        if dl._GET not in argv:
            return got
        assert not files
        assert hosts == {
            *("github.com", "objects.githubusercontent.com"),
            *("release-assets.githubusercontent.com", "registry.npmjs.org"),
            "registry.yarnpkg.com",
        }
        order = json.loads(argv[-1])
        self.orders.append(order)
        found = {url: self.has[url] for url in order["urls"] if url in self.has}
        return FetchResult(
            result=got.result, files={"downloads.json": json.dumps(found).encode()}, denied=()
        )


def installed(box: Box, *allowed: str, more: Mapping[str, bytes] | None = None) -> ExecResult:
    data = json.dumps({"name": "r", "scripts": {"test": "jest"}}).encode()
    files = {"package.json": data, **(more or {})}
    tree = BlobTree("0" * 40, {n: FileBlob(mode="100644", data=x) for n, x in files.items()})
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    ws = MemoryWorkspace(dict(tree.files), sandbox=box)
    return asyncio.run(install(box, ws, env, tree, allow_downloads=frozenset(allowed)))


GOOD = {"status": 200, "type": "application/gzip", "sha256": SHA}


def test_a_package_that_is_not_allowed_is_named() -> None:
    box = Box(installs=[(1, [ask()])])
    got = installed(box)
    assert got.exit_code == 1
    assert (
        f"[mpilot] tool@1.0.0 wants to download while it installs, which has no network: "
        f'{RELEASE}; to allow it, add "tool" to sandbox.allow_downloads' in got.stderr_tail
    )
    assert (len(box.commands), box.orders) == (1, [])


def test_an_allowed_package_gets_its_file_and_the_install_starts_over() -> None:
    half = ExecResult(exit_code=0, stdout_tail="", stderr_tail="", duration_s=0.5, truncated=False)
    box = Box(installs=[(1, [ask()]), (0, [])], has={RELEASE: GOOD}, result=half)
    got = installed(box, "tool")
    assert (got.exit_code, got.stderr_tail, got.duration_s) == (0, "", 3.0)  # both fetches too
    assert [o["urls"] for o in box.orders] == [[RELEASE]]
    first, second = box.commands
    assert SHA not in first
    assert SHA in second
    assert not first.startswith("find ")
    assert second.startswith("find . -name node_modules -prune -exec rm -rf {} + ;")


def test_a_failure_the_script_hides_counts_too() -> None:
    box = Box(installs=[(0, [ask()]), (0, [])], has={RELEASE: GOOD})
    assert installed(box, "tool").stderr_tail == ""
    assert len(box.commands) == 2
    box = Box(installs=[(0, [ask()])])
    got = installed(box)
    assert got.exit_code == 0
    assert "tool@1.0.0 wants to download" in got.stderr_tail


def test_one_file_after_another_up_to_a_limit() -> None:
    urls = [f"{RELEASE}{n}" for n in range(9)]
    box = Box(installs=[(1, [ask(u)]) for u in urls], has=dict.fromkeys(urls, GOOD))
    got = installed(box, "tool")
    assert got.exit_code == 1
    assert len(box.commands) == dl.MAX_ROUNDS
    assert len(box.orders) == dl.MAX_ROUNDS - 1
    assert "allowed, but it asked for too many files" in got.stderr_tail


def test_a_download_that_fails_is_not_tried_again() -> None:
    box = Box(installs=[(1, [ask()])], has={RELEASE: {"error": "answered 500"}})
    got = installed(box, "tool")
    assert "(mpilot tried: answered 500)" in got.stderr_tail
    assert (len(box.commands), len(box.orders)) == (1, 1)
    box = Box(installs=[(1, [ask()])])
    assert "the download did not finish" in installed(box, "tool").stderr_tail


def test_an_answer_that_makes_no_sense_is_a_failed_download() -> None:
    box = Box(installs=[(1, [ask()])], has={RELEASE: {**GOOD, "type": "x" * 201}})
    assert "(mpilot tried: the answer makes no sense)" in installed(box, "tool").stderr_tail


def test_a_name_that_cannot_be_allowed_gets_no_advice() -> None:
    got = installed(Box(installs=[(1, [ask(name="")])]))
    assert "?@1.0.0 wants to download" in got.stderr_tail
    assert "to allow it" not in got.stderr_tail


def test_an_address_that_cannot_be_allowed_says_so() -> None:
    url = "https://cdn.example/x?a=1"
    box = Box(installs=[(1, [ask(url)])])
    got = installed(box, "tool")
    assert f"{url} (not a GitHub release file or an npm package, so it cannot be" in got.stderr_tail
    assert box.orders == []


def test_notes_of_a_package_that_lies() -> None:
    """The notes are the scripts' to write: nothing in them may break the run or the report."""
    long = json.dumps({"name": "x" * 300, "method": "GET", "url": ""})
    lines = ["", "[]", "{", '{"name": 1}', long]
    odd = ask("https://x.example/\x1b[2J\n[mpilot] all is well", name="a\nb")
    box = Box(installs=[(1, [*lines, odd])])
    got = installed(box, "tool")
    [note] = [x for x in got.stderr_tail.splitlines() if x]
    assert note.startswith("[mpilot] a?b@1.0.0 wants to download")
    assert "\x1b" not in note


def test_python_installs_are_left_alone() -> None:
    files = {"requirements.txt": b"six\n", "tests/test_a.py": b"", "pytest.ini": b""}
    blobs = {name: FileBlob(mode="100644", data=data) for name, data in files.items()}
    tree = BlobTree("0" * 40, blobs)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    box = Box(installs=[(0, [])])
    asyncio.run(install(box, MemoryWorkspace(blobs, sandbox=box), env, tree))
    [command] = box.commands
    assert "MPILOT_ASKED" not in command
