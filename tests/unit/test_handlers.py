"""P3-05c: the handlers from INIT to BASELINE_OK, their bench and the budget (SPEC FR-2..4, §9.5).

Real git repositories, a real mirror and workspace; the sandbox, the registry and the baseline
itself are doubles. `test_handlers_docker.py` runs the same states with everything real.
"""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fixture_repos import REPOS
from git_repos import commit, git, make_repo
from test_domain_models import SAMPLES

from mpilot.config import Config
from mpilot.core.clock import FakeClock, SystemClock
from mpilot.core.errors import (
    AttemptCapError,
    BudgetExceededError,
    ConfigError,
    InputError,
    MpilotError,
)
from mpilot.core.types import (
    ExitCode,
    FailureCategory,
    LLMCallId,
    RunId,
    StepId,
    Usage,
    exit_code_for,
)
from mpilot.core.types import RunStatus as S
from mpilot.knowledge.base import RegistryInfo
from mpilot.knowledge.registry import UnknownPackageError
from mpilot.models import domain as d
from mpilot.models.artifacts import EscalationReport
from mpilot.models.state import BudgetState
from mpilot.models.store import SqliteRunStore
from mpilot.orchestrator import handlers as h
from mpilot.orchestrator.base import CallEstimate, EventKind, RunEvent
from mpilot.orchestrator.bench import Host, RunBench, in_thread, run_cache_key
from mpilot.orchestrator.budget import RunBudget
from mpilot.orchestrator.context import StepResult
from mpilot.orchestrator.machine import RunDriver
from mpilot.orchestrator.wiring import build_driver, require_runs_filesystem
from mpilot.sandbox.base import SandboxSpec
from mpilot.sandbox.disk import GIB, RunsFilesystem
from mpilot.sandbox.images import ImageError
from mpilot.testing.infra_doubles import FakeDriver, FakeSandbox
from mpilot.vcs.base import RepoRef, attempt_ref, phase_ref
from mpilot.vcs.intake import IntakeResult, intake
from mpilot.vcs.mirror import HostMirror
from mpilot.verify.bump import BumpError, BumpResult
from mpilot.verify.sandbox_io import UnreadableError

BUDGETS = d.Budgets(
    max_turns=300, max_tokens=8_000_000, minutes_cap=1, max_attempts_run=3, max_attempts_step=2
)
DIGEST = "mpilot/node@sha256:" + "a" * 64


class OnlyJest:
    """The registry knows one package."""

    async def lookup(self, package: str, ecosystem: d.Ecosystem) -> RegistryInfo:
        if package != "jest":
            raise UnknownPackageError(f"no package {package!r}")
        versions = ("29.7.0", "30.0.0")
        return RegistryInfo(
            package=package, ecosystem=ecosystem, versions=versions, latest_stable="30.0.0"
        )


class KeptDriver(FakeDriver):
    """Remembers its sandboxes and the order of what it was asked. `create` can go wrong and
    leave a container behind: by failing, or by not ending before it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.boxes: list[FakeSandbox] = []
        self.asked: list[str] = []
        self.goes_wrong: str | None = None
        self.creating = asyncio.Event()

    async def create(self, spec: SandboxSpec) -> FakeSandbox:
        self.asked.append("create")
        if self.goes_wrong is not None:
            self.leftovers[spec.run_id] = 1
            self.creating.set()
            if self.goes_wrong == "hangs":
                await asyncio.sleep(3600)
            raise OSError("the daemon went away")
        self.boxes.append(await super().create(spec))
        return self.boxes[-1]

    async def reap(self, run_id: RunId) -> int:
        self.asked.append("reap")
        return await super().reap(run_id)


def baseline(run_id: RunId, *problems: d.BaselineProblem) -> d.Baseline:
    made = SAMPLES[d.Baseline]()
    assert isinstance(made, d.Baseline)
    runs = [r.model_copy(update={"run_id": run_id}) for r in made.runs]
    return made.model_copy(update={"run_id": run_id, "runs": runs, "problems": list(problems)})


@dataclass
class World:
    """One store, one `runs/`, and drivers that come and go as processes do."""

    tmp: Path
    store: SqliteRunStore
    config: Config
    sandboxes: KeptDriver = field(default_factory=KeptDriver)
    host_problem: Exception | None = None
    preflights: int = 0
    baselines: list[dict[str, Any]] = field(default_factory=list)
    #: What the baseline ends with: problems, or an exception.
    answer: Callable[[RunId], d.Baseline] = baseline
    handlers: dict[S, Any] = field(default_factory=lambda: dict(h.HANDLERS))

    @property
    def runs(self) -> Path:
        return self.tmp / "runs"

    def preflight(self) -> None:
        self.preflights += 1
        if self.host_problem is not None:
            raise self.host_problem

    def host(self) -> Host:
        return Host(
            config=self.config,
            runs_dir=self.runs,
            sandboxes=self.sandboxes,
            image_ref=lambda tag: DIGEST,
            registry=OnlyJest(),
            preflight=self.preflight,
        )

    def driver(self) -> RunDriver[RunBench]:
        host, clock = self.host(), SystemClock()
        return RunDriver(
            self.store,
            self.handlers,
            open_bench=lambda run: RunBench(host, run),
            budget_for=lambda run, state: RunBudget(run.budgets, state, clock),
            config_hash="cfg",
            preflight=host.preflight,
            poll_s=0.01,
        )

    def start(self, **over: Any) -> RunId:
        base: dict[str, Any] = {
            "repo": str(self.tmp / "repo"),
            "goal": "upgrade jest to 30",
            "budgets": BUDGETS,
        }
        return go(self.driver().start(d.RunRequest(**(base | over))))

    def drive(self, run_id: RunId) -> S:
        return go(self.driver().drive(run_id))

    def reason(self, run_id: RunId) -> str:
        return self.store.get_run(run_id).terminal_reason or ""

    def logged(self, run_id: RunId) -> list[str]:
        return [e.data["message"] for e in self.store.events(run_id) if e.kind is EventKind.LOG]


def go[T](work: Coroutine[Any, Any, T]) -> T:
    async def bounded() -> T:
        return await asyncio.wait_for(work, 30)

    return asyncio.run(bounded())


def node_repo(path: Path) -> Path:
    make_repo(path)
    shutil.copytree(REPOS / "node-green", path, dirs_exist_ok=True)
    commit(path, {})
    return path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    node_repo(tmp_path / "repo")
    (tmp_path / "runs").mkdir()
    store = SqliteRunStore.open(tmp_path / "mpilot.db")
    config = Config()
    sandbox = config.sandbox.model_copy(update={"disk_gb": 3, "allow_downloads": ["electron"]})
    config = config.model_copy(update={"sandbox": sandbox})
    made = World(tmp_path, store, config)

    async def run_baseline(sb: Any, ws: Any, detection: Any, tree: Any, **kw: Any) -> d.Baseline:
        made.baselines.append({"sb": sb, "ws": ws, "detection": detection, "tree": tree, **kw})
        return made.answer(kw["run_id"])

    monkeypatch.setattr(h, "run_baseline", run_baseline)
    yield made
    store.close()


# ---------------------------------------------------------------- INIT to BASELINE_OK


def test_a_run_reaches_baseline_ok(world: World) -> None:
    run_id = world.start()
    # BASELINE_OK has no handler yet, so the run ends there and says so
    assert world.drive(run_id) is S.END_ERROR
    assert "BASELINE_OK" in world.reason(run_id)
    run = world.store.get_run(run_id)
    assert run.input_error is False
    assert run.base_sha == git(world.tmp / "repo", "rev-parse", "HEAD")
    assert run.env is not None
    assert run.env.language is d.Ecosystem.NODE
    assert run.env.image_digest == DIGEST
    assert run.spec is not None
    assert world.store.rows(run_id, d.Baseline) == [baseline(run_id)]
    assert world.store.rows(run_id, d.TestResult) == baseline(run_id).runs


def test_the_workspace_is_the_base_commit(world: World) -> None:
    run_id = world.start()
    (world.tmp / "repo" / "not-committed.txt").write_text("x")
    world.drive(run_id)
    workspace = world.runs / run_id / "workspace"
    tracked = git(world.tmp / "repo", "ls-files").splitlines()
    found = [p.relative_to(workspace).as_posix() for p in workspace.rglob("*") if p.is_file()]
    assert sorted(found) == sorted(tracked)


def test_the_sandbox_gets_the_configured_limits(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    [spec] = world.sandboxes.created
    limits = world.config.sandbox
    assert (spec.limits.cpus, spec.limits.memory_gb) == (limits.cpus, limits.memory_gb)
    assert (spec.limits.disk_gb, spec.limits.pids) == (3, limits.pids)
    assert spec.workspace_host_path == world.runs / run_id / "workspace"
    assert spec.image == DIGEST
    assert spec.run_id == run_id
    [box] = world.sandboxes.boxes
    assert box.destroyed


def test_the_baseline_gets_the_configured_rules(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    [call] = world.baselines
    assert call["runs"] == world.config.baseline.runs
    assert call["max_flaky_pct"] == world.config.baseline.max_flaky_pct
    assert call["allow_downloads"] == {"electron"}
    assert call["sb"] is world.sandboxes.boxes[0]
    assert call["tree"].commit == world.store.get_run(run_id).base_sha
    assert call["detection"].profile == world.store.get_run(run_id).env


def test_a_tree_may_be_as_big_as_the_sandboxs_disk(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§9.5: the host's reads of the workspace are capped at `sandbox.disk_gb`."""
    from mpilot.orchestrator import bench

    caps: list[int] = []
    real = bench.HostWorkspace

    def spy(root: Path, **kw: Any) -> Any:
        caps.append(kw["max_tree_bytes"])
        return real(root, **kw)

    monkeypatch.setattr(bench, "HostWorkspace", spy)
    world.drive(world.start())
    assert caps
    assert set(caps) == {3 * GIB}


def test_sandbox_time_is_counted(world: World) -> None:
    def slow(run_id: RunId) -> d.Baseline:
        time.sleep(0.05)
        return baseline(run_id)

    world.answer = slow
    run_id = world.start()
    world.drive(run_id)
    last = world.store.latest_checkpoint(run_id)
    assert last is not None
    assert last.budget.spent.sandbox_seconds >= 0.05


def test_a_request_override_beats_the_config(world: World) -> None:
    run_id = world.start(test_cmd="npx jest --ci")
    world.drive(run_id)
    env = world.store.get_run(run_id).env
    assert env is not None
    assert env.test_cmd == "npx jest --ci"
    assert env.detection_sources["test_cmd"] == "override"


def test_the_config_beats_what_is_detected(world: World) -> None:
    detect = world.config.detect.model_copy(update={"test_cmd": "npx jest --silent"})
    world.config = world.config.model_copy(update={"detect": detect})
    run_id = world.start()
    world.drive(run_id)
    env = world.store.get_run(run_id).env
    assert env is not None
    assert env.test_cmd == "npx jest --silent"


def test_a_run_starts_at_the_ref_it_was_given(world: World) -> None:
    repo = world.tmp / "repo"
    first = git(repo, "rev-parse", "HEAD")
    git(repo, "branch", "old")
    commit(repo, {"new.txt": "x"})
    run_id = world.start(ref="old")
    world.drive(run_id)
    assert world.store.get_run(run_id).base_sha == first
    assert not (world.runs / run_id / "workspace" / "new.txt").exists()


def test_the_run_keeps_githubs_name_for_the_repository(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def moved(*args: Any, **kwargs: Any) -> IntakeResult:
        found = await intake(str(world.tmp / "repo"), args[1], **{**kwargs, "ref": None})
        return replace(found, repo=RepoRef(owner="new", name="name"))

    monkeypatch.setattr("mpilot.orchestrator.bench.intake", moved)
    run_id = world.start(repo="https://github.com/old/name")
    world.drive(run_id)
    assert world.store.get_run(run_id).repo_url == "https://github.com/new/name"


def test_a_run_has_one_sandbox(world: World) -> None:
    run_id = world.start()
    interrupt_in(world, run_id, S.ENV_DETECTED, after=False)
    env = world.store.get_run(run_id).env
    assert env is not None
    bench = RunBench(world.host(), world.store.get_run(run_id))

    async def twice() -> bool:
        first, _ = await bench.sandbox(env)
        second, _ = await bench.sandbox(env)
        return first is second

    assert go(twice())
    assert len(world.sandboxes.created) == 1


# ---------------------------------------------------------------- what a baseline can end in


def problem(kind: d.BaselineStop) -> Callable[[RunId], d.Baseline]:
    return lambda run_id: baseline(run_id, d.BaselineProblem(kind=kind, message=f"it is {kind}"))


def test_a_red_baseline_ends_the_run(world: World) -> None:
    world.answer = problem(d.BaselineStop.TESTS_RED)
    run_id = world.start()
    assert world.drive(run_id) is S.END_BASELINE_RED
    assert world.reason(run_id) == "it is tests_red"
    assert len(world.store.rows(run_id, d.TestResult)) == len(baseline(run_id).runs)
    assert world.store.rows(run_id, EscalationReport) == []


def test_a_baseline_that_cannot_be_judged_is_escalated_with_a_report(world: World) -> None:
    world.answer = problem(d.BaselineStop.PASSED_IDS_UNKNOWN)
    run_id = world.start()
    assert world.drive(run_id) is S.END_ESCALATED
    [report] = world.store.rows(run_id, EscalationReport)
    assert report.category is FailureCategory.TEST_INFRA
    assert "it is passed_ids_unknown" in report.report_md
    assert (world.runs / run_id / "report.md").read_text() == report.report_md


def test_an_unreadable_checkout_ends_the_run(world: World) -> None:
    def unreadable(run_id: RunId) -> d.Baseline:
        raise UnreadableError("src is a link")

    world.answer = unreadable
    run_id = world.start()
    assert world.drive(run_id) is S.END_ERROR
    assert "src is a link" in world.reason(run_id)
    assert world.store.get_run(run_id).input_error is False
    assert world.sandboxes.boxes[0].destroyed


# ---------------------------------------------------------------- what the user got wrong


def ends_as_an_input_error(world: World, run_id: RunId, *said: str) -> None:
    status = world.drive(run_id)
    run = world.store.get_run(run_id)
    assert status is S.END_ERROR
    assert exit_code_for(run.status, input_error=run.input_error) is ExitCode.INPUT_ERROR
    for text in said:
        assert text in world.reason(run_id)


def test_a_folder_that_is_not_a_repository(world: World) -> None:
    (world.tmp / "plain").mkdir()
    ends_as_an_input_error(world, world.start(repo=str(world.tmp / "plain")))
    assert world.sandboxes.created == []


def test_a_repository_over_the_limit(world: World) -> None:
    commit(world.tmp / "repo", {"big.bin": bytes(range(256)) * 4096 * 2})
    small = world.config.intake.model_copy(update={"max_repo_mb": 1})
    world.config = world.config.model_copy(update={"intake": small})
    ends_as_an_input_error(world, world.start())


def test_a_repository_without_a_test_command(world: World) -> None:
    repo = make_repo(world.tmp / "untested")
    commit(repo, {"package.json": '{"name": "x", "version": "1.0.0"}'})
    ends_as_an_input_error(world, world.start(repo=str(repo)), "--test-cmd")


def test_an_unknown_package_is_found_before_the_baseline(world: World) -> None:
    ends_as_an_input_error(world, world.start(goal="upgrade nosuch to 2"), "nosuch")
    assert world.baselines == []


def test_a_bot_pr_alone_is_not_supported_yet(world: World) -> None:
    asked = {"goal": None, "bot_pr_url": "https://github.com/o/r/pull/1"}
    ends_as_an_input_error(world, world.start(**asked), "FR-19")
    [run] = world.store.list_runs()
    assert not (world.runs / run.id / "mirror").exists()


# ---------------------------------------------------------------- the host


def test_a_host_that_cannot_run_gets_no_run(world: World) -> None:
    world.host_problem = ConfigError("runs/ is on the root filesystem")
    with pytest.raises(ConfigError, match="root filesystem"):
        world.start()
    assert world.store.list_runs() == []


def test_the_request_is_checked_before_the_host(world: World) -> None:
    with pytest.raises(InputError, match="--test-cmd"):
        world.start(test_cmd="npm test\nrm x")
    assert world.preflights == 0


def test_a_run_can_be_cancelled_on_a_host_that_cannot_run(world: World) -> None:
    run_id = world.start()
    world.host_problem = ConfigError("runs/ is gone")
    go(world.driver().cancel(run_id))
    assert world.store.get_run(run_id).status is S.END_CANCELLED


def test_the_runs_filesystem_check_names_its_problems(tmp_path: Path) -> None:
    def check(path: Path, *, disk_gb: int) -> RunsFilesystem:
        assert (path, disk_gb) == (tmp_path, 7)
        return RunsFilesystem(path, "/", "", "", 0, False, ("on the root", "too small"), ())

    with pytest.raises(ConfigError, match="on the root; too small"):
        require_runs_filesystem(tmp_path, 7, check)

    def fine(path: Path, *, disk_gb: int) -> RunsFilesystem:
        return RunsFilesystem(path, "/", "", "", 0, False, (), ("a real partition",))

    require_runs_filesystem(tmp_path, 7, fine)


class NoDocker:
    """A Docker client with images and nothing else running."""

    class api:  # noqa: N801
        @staticmethod
        def containers(**_: Any) -> list[Any]:
            return []

        networks = containers

    class images:  # noqa: N801
        @staticmethod
        def get(tag: str) -> Any:
            name = tag.rsplit(":", 1)[0]
            return SimpleNamespace(attrs={"RepoDigests": [f"{name}@sha256:{'a' * 64}"]})


def wired(world: World, runs_dir: Path, **over: Any) -> RunDriver[RunBench]:
    """What `mpilot run` will use."""
    paths = world.config.paths.model_copy(update={"runs_dir": runs_dir})
    config = world.config.model_copy(update={"paths": paths})
    client = cast(Any, NoDocker())
    return build_driver(config, world.store, client, registry=OnlyJest(), **over)


def request(world: World) -> d.RunRequest:
    repo = str(world.tmp / "repo")
    return d.RunRequest(repo=repo, goal="upgrade jest to 30", budgets=BUDGETS)


def test_the_real_driver_refuses_a_host_without_a_runs_directory(world: World) -> None:
    missing = world.tmp / "missing"
    with pytest.raises(ConfigError, match="does not exist"):
        go(wired(world, missing).start(request(world)))
    assert world.store.list_runs() == []
    assert not missing.exists()


def test_the_real_driver_writes_nothing_where_runs_are_not_safe(world: World) -> None:
    def unsafe(path: Path, *, disk_gb: int) -> RunsFilesystem:
        return RunsFilesystem(path, "/", "", "", 0, False, ("not here please",), ())

    with pytest.raises(ConfigError, match="not here please"):
        go(wired(world, world.runs, check_runs=unsafe).start(request(world)))
    assert world.store.list_runs() == []
    assert list(world.runs.iterdir()) == []


def test_the_real_driver_is_built_from_the_config_and_the_run(world: World) -> None:
    lease = world.config.driver.model_copy(update={"lease_ttl_s": 7})
    world.config = world.config.model_copy(update={"driver": lease})
    run = world.store.get_run(world.start())
    clock = FakeClock()
    driver = wired(world, Path("runs"), wait_for_approval=False, clock=clock)
    assert driver._ttl_s == 7
    assert driver._wait_for_approval is False
    bench = driver._open_bench(run)
    assert bench.run_dir == Path.cwd() / "runs" / run.id  # Docker mounts absolute paths only
    assert isinstance(bench.host.registry, OnlyJest)
    budget = driver._budget_for(run, BudgetState())  # the run's caps, not the config's
    clock.advance(61)
    with pytest.raises(BudgetExceededError, match="over 1 minutes"):
        budget.check_time()


def test_the_real_driver_cancels_a_run_whose_folder_is_gone(world: World) -> None:
    run_id = world.start()
    go(wired(world, world.tmp / "missing").cancel(run_id))
    assert world.store.get_run(run_id).status is S.END_CANCELLED


# ---------------------------------------------------------------- a crash, and the next process


def interrupt_in(world: World, run_id: RunId, state: S, *, after: bool = True) -> None:
    """Drive the run and stop the driver in `state`: when the state's work is done but its change
    is not recorded, or (`after=False`) when the work starts."""
    real, reached = world.handlers[state], asyncio.Event()

    async def stuck(ctx: Any) -> Any:
        if after:
            await real(ctx)
        reached.set()
        await asyncio.sleep(3600)

    async def main() -> None:
        task = asyncio.create_task(world.driver().drive(run_id))
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    world.handlers[state] = stuck
    go(main())
    world.handlers[state] = real


@pytest.mark.parametrize("state", [S.INIT, S.CLONED, S.ENV_DETECTED])
def test_a_run_goes_on_after_a_crash_in(world: World, state: S) -> None:
    run_id = world.start()
    interrupt_in(world, run_id, state)
    assert world.store.get_run(run_id).status is state
    assert world.drive(run_id) is S.END_ERROR
    assert "BASELINE_OK" in world.reason(run_id)
    assert len(world.baselines) == 1  # stored before the crash: found, not measured again
    assert len(world.store.rows(run_id, d.Baseline)) == 1
    assert world.store.rows(run_id, d.TestResult) == baseline(run_id).runs


def test_an_interrupted_clone_starts_over(world: World) -> None:
    run_id = world.start()
    run_dir = world.runs / run_id
    (run_dir / "mirror").mkdir(parents=True)
    (run_dir / "mirror" / "half").write_text("x")
    (run_dir / ".intake-abc").mkdir()
    world.drive(run_id)
    assert "BASELINE_OK" in world.reason(run_id)
    assert not (run_dir / "mirror" / "half").exists()
    assert not (run_dir / ".intake-abc").exists()


def test_a_run_interrupted_before_its_clone_starts_over(world: World) -> None:
    run_id = world.start()
    interrupt_in(world, run_id, S.INIT, after=False)  # no base commit is known yet
    world.drive(run_id)
    assert "BASELINE_OK" in world.reason(run_id)


def test_a_resume_on_a_host_that_cannot_run_leaves_the_run(world: World) -> None:
    run_id = world.start()
    interrupt_in(world, run_id, S.ENV_DETECTED, after=False)
    world.host_problem = ConfigError("runs/ is on the root filesystem")
    with pytest.raises(ConfigError):
        world.drive(run_id)
    assert world.store.get_run(run_id).status is S.ENV_DETECTED
    world.host_problem = None
    world.drive(run_id)
    assert "BASELINE_OK" in world.reason(run_id)


def test_a_resume_brings_the_base_commit_back(world: World) -> None:
    """Whatever the first sandbox left in the workspace, a `.git` included, is gone."""
    run_id = world.start()
    workspace = world.runs / run_id / "workspace"
    interrupt_in(world, run_id, S.ENV_DETECTED, after=False)
    (workspace / "package.json").write_text("changed")
    (workspace / "left").mkdir()
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("x")
    world.drive(run_id)
    assert len(world.baselines) == 1
    package = git(world.tmp / "repo", "show", "HEAD:package.json")
    assert (workspace / "package.json").read_text().strip() == package
    assert not (workspace / "left").exists()
    assert not (workspace / ".git").exists()


def test_a_resume_keeps_the_recorded_environment(world: World) -> None:
    """The image's tag may be gone since: the run stays on the digest it started with. The
    language too, in a repository that by now would be ambiguous."""
    run_id = world.start()
    interrupt_in(world, run_id, S.CLONED)
    env = world.store.get_run(run_id).env
    assert env is not None
    both = node_repo(world.tmp / "both")
    commit(both, {"requirements.txt": "pytest==8.0.0\n", "tests/test_a.py": "def test_a(): ..."})

    def gone(tag: str) -> str:
        raise ImageError(f"{tag}: not built on this host")

    host = replace(world.host(), image_ref=gone)
    bench = RunBench(host, world.store.get_run(world.start(repo=str(both))))
    request = world.store.get_run(bench.run_id).request
    go(bench.clone(request))
    with pytest.raises(InputError, match="both"):
        go(bench.detect(request))
    assert go(bench.detect(request, env)).profile == env


def test_leftovers_are_reaped_first(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    assert world.sandboxes.reaped == [run_id]
    assert world.sandboxes.asked == ["reap", "create"]


def test_what_an_interrupted_fetch_left_is_removed(world: World, tmp_path: Path) -> None:
    run_id = world.start()
    bench = RunBench(world.host(), world.store.get_run(run_id))
    folder = bench.run_dir / "fetch-0123456789ab"
    (folder / "sub").mkdir(parents=True)
    (tmp_path / "kept").write_text("x")
    (folder / "sub" / "link").symlink_to(tmp_path / "kept")
    (folder / "sub").chmod(0o500)
    (bench.run_dir / "workspace").mkdir()
    go(bench.reap())
    assert [p.name for p in bench.run_dir.iterdir()] == ["workspace"]
    assert (tmp_path / "kept").read_text() == "x"


def test_what_a_failed_creation_left_is_removed(world: World) -> None:
    world.sandboxes.goes_wrong = "fails"
    run_id = world.start()
    assert world.drive(run_id) is S.END_ERROR
    assert "the daemon went away" in world.reason(run_id)
    assert world.sandboxes.leftovers == {}


def test_what_a_cancelled_creation_left_is_removed(world: World) -> None:
    world.sandboxes.goes_wrong = "hangs"
    run_id = world.start()

    async def main() -> S:
        driving = asyncio.create_task(world.driver().drive(run_id))
        await world.sandboxes.creating.wait()
        await world.driver().cancel(run_id)
        return await driving

    assert go(main()) is S.END_CANCELLED
    assert world.sandboxes.leftovers == {}


def test_close_leaves_an_unfinished_creation_to_the_driver(world: World) -> None:
    """Not reaped here: the driver first asks whether the run is still ours."""
    run_id = world.start()
    interrupt_in(world, run_id, S.ENV_DETECTED, after=False)
    env = world.store.get_run(run_id).env
    assert env is not None
    bench = RunBench(world.host(), world.store.get_run(run_id))
    go(bench.close())  # nothing was begun: fine
    world.sandboxes.goes_wrong = "fails"
    with pytest.raises(OSError, match="went away"):
        go(bench.sandbox(env))
    before = len(world.sandboxes.reaped)
    with pytest.raises(MpilotError, match="may have been left"):
        go(bench.close())
    assert len(world.sandboxes.reaped) == before


def test_what_comes_later_says_so(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    bench = RunBench(world.host(), world.store.get_run(run_id))
    last = world.store.latest_checkpoint(run_id)
    assert last is not None
    with pytest.raises(NotImplementedError, match="P4-18"):
        go(bench.export())
    paused = last.model_copy(update={"status": S.BASELINE_OK, "export_dir": "/exports/1"})
    with pytest.raises(NotImplementedError, match="P4-18"):
        go(bench.restore(paused))


def test_a_snapshot_is_restored_before_the_base_commit(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    bench = RunBench(world.host(), world.store.get_run(run_id))
    mirror = world.runs / run_id / "mirror"
    blob = git(mirror, "hash-object", "-w", "--stdin", stdin=b"patched\n")
    tree = git(mirror, "mktree", stdin=f"100644 blob {blob}\tonly.txt\n".encode())
    sha = git(mirror, "commit-tree", tree, "-m", "x")
    git(mirror, "update-ref", "refs/mpilot/attempt/1", sha)
    last = world.store.latest_checkpoint(run_id)
    assert last is not None
    at = {"status": S.REPAIR_LOOP, "latest_snapshot_ref": "refs/mpilot/attempt/1"}
    go(bench.restore(last.model_copy(update=at)))
    workspace = world.runs / run_id / "workspace"
    assert [p.name for p in workspace.iterdir()] == ["only.txt"]


async def with_a_sandbox(world: World, run_id: RunId) -> tuple[RunBench, FakeSandbox]:
    run = world.store.get_run(run_id)
    assert run.env is not None
    bench = RunBench(world.host(), run)
    await bench.sandbox(run.env)
    return bench, world.sandboxes.boxes[-1]


def test_a_snapshot_is_taken_while_the_sandbox_is_frozen(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    (world.runs / run_id / "workspace" / "new.js").write_text("x")

    async def main() -> str:
        bench, box = await with_a_sandbox(world, run_id)
        info = await bench.snapshot(phase_ref(S.BUMPED))  # the workspace refuses unless frozen
        assert box.is_frozen is False
        diff = bench.mirror.diff(bench.mirror.base_sha, info.commit)
        assert [f.path for f in diff.files] == ["new.js"]
        return info.commit

    commit_id = go(main())
    bench = RunBench(world.host(), world.store.get_run(run_id))
    assert bench.mirror.resolve(phase_ref(S.BUMPED)) == commit_id
    assert go(bench.snapshot(attempt_ref(1))).ref == attempt_ref(1)  # no sandbox: none to freeze


def test_no_snapshot_beside_a_container_nobody_can_freeze(world: World) -> None:
    run_id = world.start()
    world.drive(run_id)
    bench = RunBench(world.host(), world.store.get_run(run_id))
    bench._creating = True  # what a failed `create` leaves
    with pytest.raises(MpilotError, match="freeze"):
        go(bench.snapshot(attempt_ref(1)))


def test_a_cancelled_snapshot_keeps_the_sandbox_frozen_until_it_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = world.start()
    world.drive(run_id)
    began, let_go = threading.Event(), threading.Event()
    frozen: list[bool] = []

    async def main() -> None:
        bench, box = await with_a_sandbox(world, run_id)

        def slow(*args: Any) -> None:
            began.set()
            let_go.wait(10)
            frozen.append(box.is_frozen)

        monkeypatch.setattr(HostMirror, "snapshot", slow)
        task = asyncio.create_task(bench.snapshot(attempt_ref(1)))
        await asyncio.to_thread(began.wait, 10)
        task.cancel()
        await asyncio.sleep(0.05)
        assert box.is_frozen
        let_go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert frozen == [True]
        assert not box.is_frozen

    go(main())


# ---------------------------------------------------------------- the parts


def test_warnings_reach_the_runs_log(world: World) -> None:
    repo = world.tmp / "repo"
    commit(repo, {".nvmrc": "19\n"})
    run_id = world.start()
    world.drive(run_id)
    logged = world.logged(run_id)
    assert any("uncommitted" in message for message in logged), logged  # from the intake
    assert any("19" in message for message in logged), logged  # from the detection


def test_the_cache_is_named_by_the_lockfiles() -> None:
    env = SAMPLES[d.EnvProfile]()
    assert isinstance(env, d.EnvProfile)
    a, b = RunId("run-a"), RunId("run-b")
    locked = env.model_copy(update={"lockfile_hashes": {"package-lock.json": "1" * 64}})
    changed = env.model_copy(update={"lockfile_hashes": {"package-lock.json": "2" * 64}})
    assert run_cache_key(a, locked) == run_cache_key(b, locked)
    assert run_cache_key(a, locked) != run_cache_key(a, changed)
    none = env.model_copy(update={"lockfile_hashes": {}})
    assert run_cache_key(a, none) != run_cache_key(b, none)
    assert len(run_cache_key(a, none)) == 64


def test_a_cancelled_caller_waits_for_the_thread() -> None:
    let_go, log = threading.Event(), []

    def work() -> None:
        let_go.wait(10)
        log.append("written")

    async def main() -> None:
        task = asyncio.create_task(in_thread(work))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.sleep(0.05)
        task.cancel()  # impatient
        await asyncio.sleep(0.05)
        assert not task.done()
        let_go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert log == ["written"]

    go(main())


def test_a_threads_error_is_the_callers() -> None:
    def work() -> None:
        raise OSError("disk full")

    with pytest.raises(OSError, match="disk full"):
        go(in_thread(work))


def test_an_escalation_without_a_cause_is_an_error(world: World) -> None:
    class Ctx:
        last = type("Last", (), {"escalation": None})()

    with pytest.raises(MpilotError, match="no recorded cause"):
        go(h.write_report(Ctx()))  # type: ignore[arg-type]


# ---------------------------------------------------------------- the budget


def test_the_time_cap_leaves_pauses_out() -> None:
    clock = FakeClock()
    budget = RunBudget(BUDGETS, BudgetState(active_seconds=30.0), clock)
    clock.advance(30)
    budget.check_time()
    budget.pause()
    budget.pause()
    clock.advance(3600)
    budget.check_time()
    budget.resume()
    budget.resume()
    assert budget.state().active_seconds == 60.0
    clock.advance(1)
    budget.resume()  # it runs already
    with pytest.raises(BudgetExceededError, match="1 minutes"):
        budget.check_time()


def test_sandbox_seconds_add_up() -> None:
    budget = RunBudget(BUDGETS, BudgetState(), FakeClock())
    budget.record_sandbox_seconds(2.0)
    budget.record_sandbox_seconds(3.0)
    assert budget.state().spent.sandbox_seconds == 5.0


def test_attempt_caps() -> None:
    budget = RunBudget(BUDGETS, BudgetState(), FakeClock())
    one, two = StepId("s1"), StepId("s2")
    assert (budget.start_attempt(one).n, budget.start_attempt(one).n_in_step) == (1, 2)
    with pytest.raises(AttemptCapError, match="step s1"):
        budget.start_attempt(one)
    third = budget.start_attempt(two)
    assert (third.n, third.n_in_step) == (3, 1)
    with pytest.raises(AttemptCapError, match="in the run"):
        budget.start_attempt(two)
    assert budget.state().attempts_total == 3


def test_nobody_can_call_a_model_uncounted() -> None:
    budget, call = RunBudget(BUDGETS, BudgetState(), FakeClock()), LLMCallId("c1")
    calls: list[Callable[[], object]] = [
        lambda: budget.precheck(call, SAMPLE_ESTIMATE),
        lambda: budget.guard(call),
        lambda: budget.record_call(call, Usage(), 1, 0.0),
    ]
    for attempt in calls:
        with pytest.raises(NotImplementedError, match="P4-16"):
            attempt()


SAMPLE_ESTIMATE = CallEstimate.model_construct()


# ---------------------------------------------------------------- PLANNED to BUMPED (P3-07)


def at_planned(world: World, monkeypatch: pytest.MonkeyPatch, outcome: object) -> list[Any]:
    """Takes a run through the states that have no handler yet, and replaces the bump: it
    writes a new manifest, asks for a commit of it, then writes what npm would."""

    async def analyzed(ctx: Any) -> StepResult:
        return StepResult(RunEvent.ANALYZED)

    async def planned(ctx: Any) -> StepResult:
        return StepResult(RunEvent.PLANNED)

    world.handlers |= {S.BASELINE_OK: analyzed, S.ANALYZED: planned}
    seen: list[Any] = []

    async def fake(sb: Any, ws: Any, detection: Any, tree: Any, spec: Any, **kw: Any) -> BumpResult:
        root = world.runs / next(world.runs.iterdir()).name / "workspace"
        (root / "package.json").write_text('{"bumped": true}')
        committed = await kw["record"]()
        seen.append((committed.read_text("package.json"), spec, kw["allow_downloads"]))
        if isinstance(outcome, BaseException):
            raise outcome
        (root / "package-lock.json").write_text('{"new": true}')
        return BumpResult(("jest 29 -> 30 (package.json)",), ("mind the gap",))

    monkeypatch.setattr(h, "bump", fake)
    return seen


def test_the_bump_ends_in_a_snapshot_named_in_the_checkpoint(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = at_planned(world, monkeypatch, None)
    run_id = world.start()
    assert world.drive(run_id) is S.END_ERROR  # BUMPED has no handler yet
    assert "BUMPED" in world.reason(run_id)
    [(manifest, spec, allowed)] = seen
    assert manifest == '{"bumped": true}'
    assert [p.name for p in spec.packages] == ["jest"]
    assert allowed == frozenset({"electron"})
    last = world.store.latest_checkpoint(run_id)
    assert last is not None
    assert last.latest_snapshot_ref == "refs/mpilot/phase/bumped"
    mirror = HostMirror.open(
        world.runs / run_id / "mirror", cast(str, world.store.get_run(run_id).base_sha)
    )
    files = mirror.read_tree(last.latest_snapshot_ref)
    assert files["package.json"].data == b'{"bumped": true}'
    assert files["package-lock.json"].data == b'{"new": true}'  # as it was after the bump
    assert {"jest 29 -> 30 (package.json)", "mind the gap"} <= {*world.logged(run_id)}


def test_a_bump_that_cannot_be_done_is_escalated(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    conflict = BumpError(FailureCategory.TRANSITIVE_INCOMPAT, "ERESOLVE: widget wants react 17")
    at_planned(world, monkeypatch, conflict)
    run_id = world.start()
    assert world.drive(run_id) is S.END_ESCALATED
    report = (world.runs / run_id / "report.md").read_text()
    assert "TRANSITIVE_INCOMPAT" in report
    assert "widget wants react 17" in report
