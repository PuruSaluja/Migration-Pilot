"""P2-20: regression tests for what the Phase 2 gate review found (no Docker).

- B1: the host's own Docker proxy settings (`~/.docker/config.json`, often with a password)
  never reach a container (NFR-6).
- B2: whatever repository code leaves where the baseline reads is a recorded problem, on a real
  `HostWorkspace`, never an exception.
- B3: a walk or an export reads at most the workspace's cap, whatever a file's length claims.
- H2: a baseline with nothing left to judge is not usable.
- M1, M3, M5: linear log parsing, a cancelled create, a lost report that is reported.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docker
import pytest
from docker.errors import APIError
from test_verify_baseline import PY_REPO, RUN, detection, done, junit_xml

from mpilot.config import BaselineSettings, SandboxSettings
from mpilot.core.errors import PathEscapeError
from mpilot.core.types import NetworkMode, new_run_id
from mpilot.models.artifacts import ArtifactRules
from mpilot.models.domain import BaselineStop
from mpilot.sandbox.base import CacheMode, ExecResult, ResourceLimits, SandboxSpec
from mpilot.sandbox.driver import DockerDriver
from mpilot.sandbox.network import EgressProxyManager
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import FakeSandbox
from mpilot.verify.baseline import run_baseline
from mpilot.verify.sandbox_io import UnreadableError, walk
from mpilot.verify.testlog import parse_log

# ---------------------------------------------------------------- B1: host proxies


@pytest.fixture
def spec(tmp_path: Path) -> SandboxSpec:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return SandboxSpec(
        run_id=new_run_id(),
        image="mpilot/python@sha256:" + "0" * 64,
        limits=ResourceLimits(cpus=1, memory_gb=1, disk_gb=1, pids=64),
        workspace_host_path=workspace,
        cache_key="k",
        cache=CacheMode.RUN,
    )


@pytest.fixture
def created(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, list[Any]]]:
    """A Docker client on a host whose `docker` is set up with a password-carrying proxy, and
    the container configurations it is asked to create (none is created)."""
    home = tmp_path / "docker"
    home.mkdir()
    proxies = dict.fromkeys(("httpProxy", "ftpProxy"), "http://alice:s3cret@proxy.corp:3128")
    (home / "config.json").write_text(json.dumps({"proxies": {"default": proxies}}))
    monkeypatch.setenv("DOCKER_CONFIG", str(home))
    client = docker.DockerClient(base_url="tcp://127.0.0.1:1", version="1.47")
    assert client.api._proxy_configs, "docker-py did not read the proxies: the test shows nothing"
    asked: list[Any] = []

    def capture(config: Any, *_: Any, **__: Any) -> Any:
        asked.append(config)
        raise APIError("captured")

    monkeypatch.setattr(client.api, "create_container_from_config", capture)
    monkeypatch.setattr(client.api, "remove_container", lambda *_, **__: None)
    yield client, asked
    client.close()


def test_the_hosts_docker_proxies_never_enter_a_container(
    created: tuple[Any, list[Any]], spec: SandboxSpec, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, asked = created
    driver = DockerDriver(client)
    for options in (
        {},
        {"install_network": "n", "extra_env": {"HTTPS_PROXY": "http://10.0.0.2:3128"}},
    ):
        with pytest.raises(APIError, match="captured"):
            driver._start(spec, "runsc", None, **options)  # type: ignore[arg-type]
    manager = EgressProxyManager(client, resolve=lambda host: ["104.16.0.35"])
    monkeypatch.setattr(manager, "_internal_subnet", lambda *_: "10.0.0.0/24")
    monkeypatch.setattr(manager, "ensure_egress_network", lambda: "mpilot-egress")
    monkeypatch.setattr(manager, "_runtime", lambda: ("runsc", None, []))
    with pytest.raises(APIError, match="captured"):
        manager._start(spec.run_id, "n", SandboxSettings(), "image")
    assert len(asked) == 3
    for config in asked:
        env = config.get("Env") or []
        assert not any("alice" in v or "s3cret" in v or "proxy.corp" in v for v in env), env
    assert "HTTPS_PROXY=http://10.0.0.2:3128" in asked[1]["Env"]


# ---------------------------------------------------------------- B2: a real workspace


Step = Callable[[Path], ExecResult]


@dataclass
class DiskSandbox(FakeSandbox):
    """A sandbox whose workspace is a real directory. `rm` really runs; `steps` answers the rest."""

    path: Path = Path("/nonexistent")
    steps: dict[str, Step] = field(default_factory=dict)

    async def exec(self, argv: Any, *, network: NetworkMode, **_: Any) -> ExecResult:
        assert not self.is_frozen
        command = argv[2]
        if command.startswith("rm "):
            ran = subprocess.run(["/bin/sh", "-c", command], cwd=self.path, check=False)  # noqa: S603
            return done(ran.returncode)
        for marker, step in self.steps.items():
            if marker in command:
                return step(self.path)
        return done()


def on_disk(tmp_path: Path, step: Step, repo: Mapping[str, str] = PY_REPO) -> Any:
    root = tmp_path / "repo"
    for name, text in repo.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    tree, env = detection(repo)
    box = DiskSandbox(path=root, steps={"--junitxml": step})
    ws = HostWorkspace(root, sandbox=box)
    try:
        return asyncio.run(run_baseline(box, ws, env, tree, run_id=RUN))
    finally:
        for path in [root, *root.rglob("*")]:
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o755)


def green(root: Path) -> ExecResult:
    (root / "mpilot-junit.xml").write_text(junit_xml(("test_x",)))
    return done()


def _locked_file(root: Path) -> None:
    (root / "secret.txt").write_text("x")
    (root / "secret.txt").chmod(0)


def _locked_dir(root: Path) -> None:
    (root / "locked").mkdir(exist_ok=True)
    (root / "locked").chmod(0)


def _fifo(root: Path) -> None:
    if not (root / "pipe").exists():
        os.mkfifo(root / "pipe")


@pytest.mark.parametrize("leave", [_locked_file, _locked_dir, _fifo])
def test_what_the_tests_leave_does_not_lose_a_green_baseline(
    tmp_path: Path, leave: Callable[[Path], None]
) -> None:
    def step(root: Path) -> ExecResult:
        if not (root / "secret.txt").exists():
            leave(root)
        return green(root)

    b = on_disk(tmp_path, step)
    assert b.problems == []
    assert b.passing_ids == {"tests.test_a::test_x"}
    assert any("could not be read again" in w for w in b.warnings)


def _report_dir(root: Path) -> None:
    (root / "mpilot-junit.xml" / "sub").mkdir(parents=True)


def _report_locked(root: Path) -> None:
    green(root)
    (root / "mpilot-junit.xml").chmod(0)


def _report_link(root: Path) -> None:
    (root / "mpilot-junit.xml").symlink_to("/etc/passwd")


@pytest.mark.parametrize("plant", [_report_dir, _report_locked, _report_link])
def test_a_report_that_cannot_be_read_is_a_recorded_problem(
    tmp_path: Path, plant: Callable[[Path], None]
) -> None:
    def step(root: Path) -> ExecResult:
        assert not os.path.lexists(root / "mpilot-junit.xml"), "the last run's is still there"
        plant(root)
        return done()

    b = on_disk(tmp_path, step)
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]
    assert not os.path.lexists(tmp_path / "repo" / "mpilot-junit.xml")


def test_a_lost_report_is_reported_when_the_output_fills_in(tmp_path: Path) -> None:
    text = "tests/test_a.py::test_x PASSED [100%]\n\n===== 1 passed in 0.01s =====\n"
    b = on_disk(tmp_path, lambda root: done(stdout=text))
    assert b.problems == []
    assert any("no JUnit report was written" in w for w in b.warnings)


# ---------------------------------------------------------------- B3: how much is read


def test_a_huge_sparse_file_is_refused_before_it_is_read(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    with (root / "sparse").open("wb") as f:
        f.truncate(1 << 42)  # 4 TiB long, no blocks: the disk meter sees nothing
    ws = HostWorkspace(root)
    assert ws.disk_usage_bytes() < 1 << 20
    start = time.monotonic()
    with pytest.raises(PathEscapeError, match="sparse"):
        ws.walk_tree(ArtifactRules())
    with pytest.raises(PathEscapeError, match="sparse"):
        ws.export_to(tmp_path / "out")
    assert time.monotonic() - start < 5
    assert not list((tmp_path / "out").glob("*")), "a partial export was left"


def test_the_cap_is_on_the_total_and_includes_its_limit(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    for name in "abc":
        (root / name).write_bytes(b"x" * 100)
    assert len(HostWorkspace(root, max_tree_bytes=300).walk_tree(ArtifactRules()).entries) == 3
    capped = HostWorkspace(root, max_tree_bytes=299)
    for read in (
        lambda: capped.walk_tree(ArtifactRules()),
        lambda: capped.export_to(tmp_path / "o"),
    ):
        with pytest.raises(PathEscapeError, match="299 bytes"):
            read()


def test_a_walk_leaves_the_event_loop_free_and_the_sandbox_frozen_until_it_ends() -> None:
    box = FakeSandbox()
    seen: list[bool] = []

    class Slow:
        def walk_tree(self, rules: ArtifactRules) -> Any:
            time.sleep(0.3)
            seen.append(box.is_frozen)
            raise PermissionError(13, "Permission denied", "x")

    async def scenario() -> int:
        ticks = 0
        work = asyncio.ensure_future(walk(box, Slow(), ArtifactRules()))  # type: ignore[arg-type]
        while not work.done():
            await asyncio.sleep(0.01)
            ticks += 1
        with pytest.raises(UnreadableError, match="Permission denied"):
            await work
        cancelled = asyncio.ensure_future(walk(box, Slow(), ArtifactRules()))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        return ticks

    assert asyncio.run(scenario()) > 5
    assert seen == [True, True], "thawed under a thread that was still reading"
    assert not box.is_frozen


def test_a_walk_of_a_vanished_root_is_unreadable_not_absent(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    ws = HostWorkspace(root)
    root.rmdir()
    with pytest.raises(UnreadableError):
        asyncio.run(walk(FakeSandbox(), ws, ArtifactRules()))


# ---------------------------------------------------------------- H2: nothing left to judge


def test_a_baseline_whose_every_test_shares_its_id_with_a_skipped_one_is_not_usable(
    tmp_path: Path,
) -> None:
    both = (
        '<testsuites><testsuite name="s"><testcase classname="tests.test_a" name="t"/>'
        '<testcase classname="tests.test_a" name="t"><skipped/></testcase></testsuite></testsuites>'
    )

    def step(root: Path) -> ExecResult:
        (root / "mpilot-junit.xml").write_text(both)
        return done()

    b = on_disk(tmp_path, step)
    assert [p.kind for p in b.problems] == [BaselineStop.PASSED_IDS_UNKNOWN]
    assert "no test can be judged" in b.problems[0].message
    assert b.end_status() is not None
    assert any("more than once" in w and "tests.test_a::t" in w for w in b.warnings)


@pytest.mark.parametrize("runs", [0, 1])
def test_fewer_than_two_runs_cannot_show_a_flaky_test(runs: int) -> None:
    tree, env = detection(PY_REPO)
    box = FakeSandbox()
    with pytest.raises(ValueError, match="at least two"):
        asyncio.run(run_baseline(box, None, env, tree, run_id=RUN, runs=runs))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="greater than or equal to 2"):
        BaselineSettings(runs=runs)


# ---------------------------------------------------------------- M1, M3


def test_a_hostile_output_line_is_read_in_linear_time() -> None:
    line = ("::a PASSED ()" * 400)[:3999]
    text = "\n".join([line + "x"] * 500 + ["tests/a.py::t PASSED [100%]", "1 passed in 0.1s"])
    start = time.monotonic()
    parsed = parse_log(text)
    assert time.monotonic() - start < 5  # one such line took half a second
    assert [c.test_id for c in parsed.cases] == ["tests.a::t"]


@pytest.mark.parametrize(
    ("line", "node"),
    [
        ("a.py::t PASSED", "a::t"),
        ("a.py::t[x PASSED (y] PASSED", "a::t[x PASSED (y]"),  # a status inside the node id
        ("a.py::t SKIPPED (no (gpu))      [  7%]", "a::t"),
        ("a.py::t[ PASSED ] FAILED [100%]", "a::t[ PASSED ]"),
    ],
)
def test_a_status_is_the_one_that_ends_the_line(line: str, node: str) -> None:
    parsed = parse_log(f"{line}\n1 passed in 0.1s\n")
    assert [c.test_id for c in parsed.cases] == [node]


def test_a_cancelled_create_destroys_the_sandbox_it_could_not_return(
    monkeypatch: pytest.MonkeyPatch, spec: SandboxSpec
) -> None:
    made: list[Any] = []

    class Box:
        destroyed = False

        async def destroy(self) -> None:
            self.destroyed = True

    def slow(self: Any, spec: SandboxSpec, *_: Any) -> Any:
        time.sleep(0.2)
        made.append(Box())
        return made[-1]

    monkeypatch.setattr(DockerDriver, "_create", slow)
    monkeypatch.setattr(DockerDriver, "_restore", slow)
    driver = DockerDriver(object())  # type: ignore[arg-type]
    (spec.workspace_host_path / "restored").write_text("x")

    async def scenario() -> None:
        calls = [
            lambda: driver.create(spec),
            lambda: driver.restore(spec, None, expected_digest=""),  # type: ignore[arg-type]
        ]
        for call in calls:
            task = asyncio.ensure_future(call())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await driver.create(spec) is made[2]  # an uncancelled one is handed over

    asyncio.run(scenario())
    assert [b.destroyed for b in made] == [True, True, False]
    assert not list(spec.workspace_host_path.iterdir()), "a half-taken restore was left"


def test_a_cancelled_create_whose_sandbox_cannot_be_destroyed_says_so(
    monkeypatch: pytest.MonkeyPatch, spec: SandboxSpec, caplog: pytest.LogCaptureFixture
) -> None:
    """P2-21 (F2): the container may still run on the workspace, so it is not emptied under
    it, and the failure travels with the cancellation instead of vanishing."""

    class Box:
        async def destroy(self) -> None:
            raise RuntimeError("container x is still there after removal")

    def slow(self: Any, spec: SandboxSpec, *_: Any) -> Any:
        time.sleep(0.2)
        return Box()

    monkeypatch.setattr(DockerDriver, "_create", slow)
    monkeypatch.setattr(DockerDriver, "_restore", slow)
    driver = DockerDriver(object())  # type: ignore[arg-type]
    kept = spec.workspace_host_path / "restored"
    kept.write_text("x")

    async def scenario() -> None:
        calls = [
            lambda: driver.create(spec),
            lambda: driver.restore(spec, None, expected_digest=""),  # type: ignore[arg-type]
        ]
        for call in calls:
            task = asyncio.ensure_future(call())
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            assert isinstance(caught.value.__cause__, RuntimeError)
            assert "still there" in " ".join(caught.value.__notes__)

    asyncio.run(scenario())
    assert kept.exists()
    assert len([r for r in caplog.records if "still there" in str(r.__dict__)]) == 2


def test_a_cancelled_restore_whose_workspace_cannot_be_emptied_says_so(
    monkeypatch: pytest.MonkeyPatch, spec: SandboxSpec
) -> None:
    class Box:
        async def destroy(self) -> None:
            pass

    def slow(self: Any, spec: SandboxSpec, *_: Any) -> Any:
        time.sleep(0.2)
        return Box()

    def stuck(self: Any) -> None:
        raise OSError("cannot empty it")

    monkeypatch.setattr(DockerDriver, "_restore", slow)
    monkeypatch.setattr(HostWorkspace, "clear", stuck)
    driver = DockerDriver(object())  # type: ignore[arg-type]

    async def scenario() -> None:
        task = asyncio.ensure_future(driver.restore(spec, None, expected_digest=""))  # type: ignore[arg-type]
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert "cannot empty it" in " ".join(caught.value.__notes__)

    asyncio.run(scenario())


def test_hashes_are_unchanged_by_the_cap(tmp_path: Path) -> None:
    data = os.urandom((1 << 20) * 2 + 7)  # over two read chunks
    (tmp_path / "f").write_bytes(data)
    entry = HostWorkspace(tmp_path).walk_tree(ArtifactRules()).entries["f"]
    assert entry.sha256 == hashlib.sha256(data).hexdigest()
