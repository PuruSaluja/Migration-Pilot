"""P3-05c: the offline fixtures through the whole driver, in the real sandbox (SPEC FR-2..4).

Each is a git repository that is cloned, detected, installed and tested as `mpilot run` will do
it. Needs `scripts/fetch-fixture-deps.py`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import docker
import pytest
from docker_helpers import client  # noqa: F401
from fixture_repos import FIXTURES, Fixture, materialize
from git_repos import commit, make_repo

from mpilot.config import Config
from mpilot.core.types import NetworkMode, RunId, RunStatus
from mpilot.knowledge.base import RegistryInfo
from mpilot.models.domain import Baseline, Budgets, RunRequest, TestResult
from mpilot.models.store import SqliteRunStore
from mpilot.orchestrator.bench import RunBench
from mpilot.orchestrator.machine import RunDriver
from mpilot.orchestrator.wiring import build_driver
from mpilot.sandbox import images as im
from mpilot.sandbox.disk import RunsFilesystem
from mpilot.sandbox.driver import LABEL_RUN
from mpilot.testing.infra_doubles import StaticRegistry
from mpilot.vcs.base import attempt_ref, phase_ref

pytestmark = pytest.mark.docker

BUDGETS = Budgets(
    max_turns=300, max_tokens=8_000_000, minutes_cap=20, max_attempts_run=40, max_attempts_step=6
)


@pytest.fixture(scope="module", autouse=True)
def _images() -> None:
    for spec in im.image_specs():
        if spec.key in ("proxy:1", "python:3.12", "node:22"):
            im.build_image(spec)


def any_filesystem(path: Path, *, disk_gb: int) -> RunsFilesystem:
    """The tests' folder is not on a loopback image; `test_disk_limits.py` checks the real rule."""
    return RunsFilesystem(path, "/", "", "", 0, False, (), ())


@dataclass
class Real:
    client: docker.DockerClient
    store: SqliteRunStore
    config: Config
    tmp: Path
    runs: list[RunId]

    def driver(self, fixture: Fixture) -> RunDriver[RunBench]:
        info = RegistryInfo(
            package="left-pad",
            ecosystem=fixture.ecosystem,
            versions=("1.0.0", "2.0.0"),
            latest_stable="2.0.0",
        )
        return build_driver(
            self.config,
            self.store,
            self.client,
            registry=StaticRegistry({"left-pad": info}),
            check_runs=any_filesystem,
            resolve=lambda host: ["104.16.0.35"],
        )

    def start(self, name: str) -> RunId:
        repo = materialize(name, self.tmp / name)
        make_repo(self.tmp / "git")
        (self.tmp / "git" / ".git").rename(repo / ".git")
        commit(repo, {})
        asked = RunRequest(repo=str(repo), goal="upgrade left-pad to 2", budgets=BUDGETS)
        run_id = asyncio.run(self.driver(FIXTURES[name]).start(asked))
        self.runs.append(run_id)
        return run_id

    def left(self, run_id: RunId) -> list[object]:
        flt = {"label": [f"{LABEL_RUN}={run_id}"]}
        api = self.client.api
        return [*api.containers(all=True, filters=flt), *api.networks(filters=flt)]


@pytest.fixture
def real(client: docker.DockerClient, tmp_path: Path) -> Iterator[Real]:  # noqa: F811
    config = Config()
    limits = config.sandbox.model_copy(update={"memory_gb": 2, "pids": 512})
    paths = config.paths.model_copy(update={"runs_dir": tmp_path / "runs"})
    store = SqliteRunStore.open(tmp_path / "mpilot.db")
    (tmp_path / "runs").mkdir()
    made = Real(
        client,
        store,
        config.model_copy(update={"sandbox": limits, "paths": paths}),
        tmp_path,
        [],
    )
    yield made
    store.close()
    for run_id in made.runs:  # only if a test failed half way
        flt = {"label": [f"{LABEL_RUN}={run_id}"]}
        for found in client.api.containers(all=True, filters=flt):
            client.api.remove_container(found["Id"], force=True)
        for net in client.api.networks(filters=flt):
            client.api.remove_network(net["Id"])


def ended(real: Real, run_id: RunId, fixture: Fixture) -> None:
    """The run stopped where the fixture's label says, with its baseline stored once."""
    run = real.store.get_run(run_id)
    [baseline] = real.store.rows(run_id, Baseline)
    assert baseline.test_count == fixture.tests, baseline
    assert baseline.flaky_ids == fixture.flaky
    if fixture.failing:
        assert run.status is RunStatus.END_BASELINE_RED
        for test in fixture.failing:
            assert test in (run.terminal_reason or "")
    else:  # BASELINE_OK has no handler yet
        assert run.status is RunStatus.END_ERROR
        assert "BASELINE_OK" in (run.terminal_reason or "")
    assert real.store.rows(run_id, TestResult) == baseline.runs
    assert len(baseline.runs) == 3
    assert real.left(run_id) == []
    bench = real.driver(fixture)._open_bench(run)
    info = asyncio.run(bench.snapshot(attempt_ref(1)))
    # what the installs, builds and test runs left would otherwise be in the pull request
    assert bench.mirror.diff(bench.mirror.base_sha, info.commit).files == []


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_each_fixture_ends_as_labelled(name: str, real: Real) -> None:
    fixture = FIXTURES[name]
    run_id = real.start(name)
    asyncio.run(real.driver(fixture).drive(run_id))
    ended(real, run_id, fixture)


def test_a_run_interrupted_in_its_baseline_is_finished_by_the_next_process(real: Real) -> None:
    fixture = FIXTURES["py-green"]
    run_id = real.start("py-green")

    def started() -> bool:
        measuring = real.store.get_run(run_id).status is RunStatus.ENV_DETECTED
        return measuring and bool(real.left(run_id))

    async def interrupted() -> None:
        task = asyncio.create_task(real.driver(fixture).drive(run_id))
        async with asyncio.timeout(60):
            while not started():
                await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(interrupted())
    assert real.store.get_run(run_id).status is RunStatus.ENV_DETECTED
    assert real.left(run_id) == []
    asyncio.run(real.driver(fixture).drive(run_id))
    ended(real, run_id, fixture)


def test_a_snapshot_of_a_real_run_holds_the_change_and_nothing_else(real: Real) -> None:
    """After a whole baseline (install, build, three test runs), with the sandbox alive."""
    fixture = FIXTURES["node-green"]
    run_id = real.start("node-green")
    driver = real.driver(fixture)
    asyncio.run(driver.drive(run_id))
    run = real.store.get_run(run_id)
    assert run.env is not None
    env, bench = run.env, driver._open_bench(run)

    async def main() -> None:
        try:
            sandbox, _ = await bench.sandbox(env)
            hide = (
                "git init -q . && git add -A && git -c user.name=x -c user.email=x@x commit -qm x"
                " && echo 'module.exports = 1;' >> src/cart.js && ln -s src/cart.js link"
                " && git update-index --skip-worktree src/cart.js && echo link > .git/info/exclude"
                " && git status --porcelain"
            )
            done = await sandbox.exec(["sh", "-c", hide], network=NetworkMode.NONE, timeout_s=60)
            assert (done.exit_code, done.stdout_tail) == (0, ""), done
            info = await bench.snapshot(phase_ref(RunStatus.BUMPED))
            again = await sandbox.exec(["true"], network=NetworkMode.NONE, timeout_s=30)
            assert again.exit_code == 0  # thawed
        finally:
            await bench.close()
        diff = bench.mirror.diff(bench.mirror.base_sha, info.commit)
        assert [(f.path, f.kind.value) for f in diff.files] == [
            ("link", "added"),
            ("src/cart.js", "modified"),
        ]

    asyncio.run(main())
    assert real.left(run_id) == []
