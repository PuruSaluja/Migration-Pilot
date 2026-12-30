"""P3-05b: the state-machine driver (SPEC §7.4, §10.1, NFR-2, NFR-4, FR-21, C6).

Scripted handlers, a fake workbench and real stores: most tests run against the in-memory double
and SQLite. Where two processes matter, they are two drivers on two connections to one file, or
a real process that is killed.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_store import sample

from mpilot.agents.router import RoutingCounters
from mpilot.core.clock import FakeClock, SystemClock
from mpilot.core.errors import (
    AttemptCapError,
    BudgetExceededError,
    CancelRequestedError,
    InputError,
    LeaseHeldError,
    LeaseLostError,
    RunEndedError,
    StoreError,
    UsageLimitError,
)
from mpilot.core.types import ExitCode, FailureCategory, RunId, StepId, ToolCallId, exit_code_for
from mpilot.core.types import RunStatus as S
from mpilot.models import domain as d
from mpilot.models.artifacts import MigrationNote
from mpilot.models.coordination import Lease, Renewal, RunControl
from mpilot.models.state import BudgetState, Checkpoint
from mpilot.models.store import SqliteRunStore
from mpilot.orchestrator.base import EventKind, Orchestrator, RunEventRecord, RunStore
from mpilot.orchestrator.base import RunEvent as E
from mpilot.orchestrator.context import Handler, RunContext, StepResult
from mpilot.orchestrator.machine import RunDriver, check_request
from mpilot.orchestrator.watch import LeaseWatch
from mpilot.testing.infra_doubles import MemoryStore, SimpleBudget

TTL = 0.6
POLL = 0.01
BUDGETS = d.Budgets(
    max_turns=300, max_tokens=8_000_000, minutes_cap=1, max_attempts_run=40, max_attempts_step=6
)
HAPPY: dict[S, E] = {
    S.INIT: E.CLONED,
    S.CLONED: E.ENV_DETECTED,
    S.ENV_DETECTED: E.BASELINE_GREEN,
    S.BASELINE_OK: E.ANALYZED,
    S.ANALYZED: E.PLANNED,
    S.PLANNED: E.BUMPED,
    S.BUMPED: E.CODEMODS_APPLIED,
    S.CODEMODS_APPLIED: E.REPAIR_STARTED,
    S.REPAIR_LOOP: E.VERIFY_GREEN,
    S.INTEGRITY_CHECK: E.INTEGRITY_PASSED,
    S.REVIEW: E.PR_OPENED,
    S.PR_OPENED: E.FINISHED,
    S.ESCALATED: E.REPORT_WRITTEN,
}
HAPPY_PATH = [*list(HAPPY)[:-1], S.END_SUCCESS]


class FakeBench:
    """Logs what is done to it. `broken` names methods that raise."""

    def __init__(self, world: World) -> None:
        self.world = world

    def _did(self, what: str) -> None:
        self.world.log.append(what)
        if what in self.world.broken:
            raise OSError(f"{what} failed")

    async def reap(self) -> None:
        self._did("reap")
        if self.world.reap_gate is not None:
            try:
                await self.world.reap_gate.wait()
            except asyncio.CancelledError:
                self.world.log.append("reap stopped")
                raise

    async def restore(self, cp: Checkpoint) -> None:
        self.world.restored.append(cp)
        self._did("restore")

    async def export(self) -> tuple[str, str]:
        self._did("export")
        return "/exports/1", "e" * 64

    async def close(self) -> None:
        run = self.world.run_id
        if run is not None:
            lease = self.world.store.current_lease(run)
            self.world.at_close.append(
                (self.world.store.get_run(run).status, lease is not None and not lease.released_at)
            )
        self._did("close")
        end = time.monotonic() + 1.5
        while self.world.stubborn_close and time.monotonic() < end:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.05)
        if self.world.close_gate is not None:
            await self.world.close_gate.wait()


type Ctx = RunContext[FakeBench]


@dataclass
class World:
    """One store, the scripted handlers, and what happened."""

    store: RunStore
    log: list[str] = field(default_factory=list)
    broken: set[str] = field(default_factory=set)
    restored: list[Checkpoint] = field(default_factory=list)
    at_close: list[tuple[S, bool]] = field(default_factory=list)
    budgets: list[SimpleBudget] = field(default_factory=list)
    handlers: dict[S, Handler[FakeBench]] = field(default_factory=dict)
    run_id: RunId | None = None
    reap_gate: asyncio.Event | None = None
    stubborn_close: bool = False  # `close` takes 1.5 s, cancelled or not
    close_gate: asyncio.Event | None = None  # `close` takes until it is set

    def __post_init__(self) -> None:
        for state, event in HAPPY.items():
            self.on(state, event)

    def on(self, state: S, *answers: Any) -> None:
        """What `state`'s handler does, visit by visit (the last answer repeats): an event, a
        `StepResult`, an exception to raise, or an async function of the context."""
        left = list(answers)

        async def handler(ctx: Ctx) -> StepResult:
            self.log.append(state.value)
            answer = left.pop(0) if len(left) > 1 else left[0]
            if state is S.ANALYZED and answer is E.PLANNED:
                ctx.put(sample(d.Plan, id=f"plan-{ctx.run_id}", run_id=ctx.run_id, approved=None))
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, StepResult):
                return answer
            if isinstance(answer, E):
                return StepResult(answer)
            result: StepResult = await answer(ctx)
            return result

        self.handlers[state] = handler

    def budget(self, run: d.Run, state: BudgetState) -> SimpleBudget:
        self.budgets.append(SimpleBudget(run.budgets, state))
        return self.budgets[-1]

    def driver(self, **over: Any) -> RunDriver[FakeBench]:
        settings: dict[str, Any] = {"lease_ttl_s": TTL, "poll_s": POLL, "grace_s": 0.3} | over
        store = settings.pop("store", self.store)
        return RunDriver(
            store,
            self.handlers,
            open_bench=lambda run: FakeBench(self),
            budget_for=self.budget,
            config_hash="cfg",
            **settings,
        )

    async def start(self, **request: Any) -> RunId:
        self.run_id = await self.driver().start(asked(**request))
        return self.run_id

    # -- reading back

    @property
    def run(self) -> d.Run:
        assert self.run_id is not None
        return self.store.get_run(self.run_id)

    @property
    def last(self) -> Checkpoint:
        assert self.run_id is not None
        cp = self.store.latest_checkpoint(self.run_id)
        assert cp is not None
        return cp

    def states(self) -> list[str]:
        """The states the event log says the run went through."""
        assert self.run_id is not None
        changes = [
            e.data
            for e in self.store.events(self.run_id)
            if e.kind is EventKind.STATE_CHANGED and e.data["from"] != e.data["to"]
        ]
        return [S.INIT.value, *(c["to"] for c in changes)]


def asked(**over: Any) -> d.RunRequest:
    base: dict[str, Any] = {
        "repo": "https://github.com/o/r",
        "goal": "upgrade react to 18",
        "budgets": BUDGETS,
    }
    return d.RunRequest(**(base | over))


def go[T](work: Coroutine[Any, Any, T]) -> T:
    async def bounded() -> T:
        return await asyncio.wait_for(work, 20)

    return asyncio.run(bounded())


async def until(what: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not what():
            await asyncio.sleep(0.005)


async def forever(ctx: Ctx) -> StepResult:
    await asyncio.sleep(3600)
    raise AssertionError("not reached")


@pytest.fixture(params=["memory", "sqlite"])
def world(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[World]:
    if request.param == "memory":
        yield World(MemoryStore(clock=SystemClock()))
        return
    store = SqliteRunStore.open(tmp_path / "mpilot.db")
    yield World(store)
    store.close()


@pytest.fixture
def two(tmp_path: Path) -> Iterator[tuple[World, RunStore]]:
    """A world, and a second connection to its database: another process."""
    first = SqliteRunStore.open(tmp_path / "mpilot.db")
    second = SqliteRunStore.open(tmp_path / "mpilot.db")
    yield World(first), second
    second.close()
    first.close()


def test_conformance() -> None:
    driver: Orchestrator = World(MemoryStore()).driver()
    assert isinstance(driver, Orchestrator)


# ---------------------------------------------------------------- start


def test_start_keeps_the_request(world: World) -> None:
    run_id = go(world.start(approve_plan=True, ref="main", test_cmd="npm test"))
    run = world.store.get_run(run_id)
    assert run.status is S.INIT
    assert run.request == asked(approve_plan=True, ref="main", test_cmd="npm test")
    assert run.approval_required is True
    assert run.spec is None
    assert run.config_hash == "cfg"
    assert run.budgets == BUDGETS
    assert world.log == []  # nothing was driven


def test_no_approval_unless_asked(world: World) -> None:
    go(world.start())
    assert world.run.approval_required is False


@pytest.mark.parametrize(
    "bad",
    [
        {"repo": "https://user:hunter2@example.com/x"},
        {"repo": "/no/such/folder"},
        {"goal": "make it nice"},
        {"goal": None, "package": "not a name"},
        {"goal": None, "replace": ("a", "not a name")},
    ],
)
def test_start_refuses_what_nobody_can_read(world: World, bad: dict[str, Any]) -> None:
    with pytest.raises(InputError):
        go(world.start(**bad))
    assert world.store.list_runs() == []


def test_a_local_folder_becomes_absolute(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()  # the tests run in tmp_path
    assert check_request(asked(repo="app")).repo == str(tmp_path / "app")


def test_other_ways_to_say_what_to_do() -> None:
    check_request(asked(goal=None, bot_pr_url="https://github.com/o/r/pull/1"))
    check_request(asked(goal=None, package="react", to_version="18"))
    check_request(asked(goal=None, replace=("moment", "dayjs")))


# ---------------------------------------------------------------- the whole way


def test_a_run_goes_through_every_state(world: World) -> None:
    go(world.start())
    assert world.run_id is not None
    assert go(world.driver().drive(world.run_id)) is S.END_SUCCESS
    assert world.states() == [s.value for s in HAPPY_PATH]
    assert world.log == ["reap", *(s.value for s in HAPPY_PATH[:-1]), "close"]
    assert world.run.status is S.END_SUCCESS
    assert world.run.terminal_reason is None
    lease = world.store.current_lease(world.run_id)
    assert lease is None or lease.released_at is not None


def test_teardown_comes_before_the_ending_and_under_the_lease(world: World) -> None:
    go(world.start())
    assert world.run_id is not None
    go(world.driver().drive(world.run_id))
    assert world.at_close == [(S.PR_OPENED, True)]


def test_an_ended_run_cannot_be_driven(world: World) -> None:
    run_id = go(world.start())
    go(world.driver().drive(run_id))
    with pytest.raises(RunEndedError):
        go(world.driver().resume(run_id))


def test_only_one_driver(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.CLONED, forever)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: S.CLONED in world.log)
        with pytest.raises(LeaseHeldError):
            await world.driver().drive(run_id)
        driving.cancel()
        await asyncio.wait({driving})

    go(scenario())


def test_a_state_without_a_handler_is_an_error(world: World) -> None:
    run_id = go(world.start())
    del world.handlers[S.BASELINE_OK]
    assert go(world.driver().drive(run_id)) is S.END_ERROR
    assert "cannot continue a run from BASELINE_OK" in (world.run.terminal_reason or "")


# ---------------------------------------------------------------- what handlers may do


@pytest.mark.parametrize(
    "step",
    [
        E.CANCELLED,
        E.PLAN_APPROVED,
        E.BUDGET_EXCEEDED,
        E.FAILED,
        E.USAGE_LIMIT,
        E.BUMPED,  # no such edge from CLONED
        StepResult(E.ENV_DETECTED, changes={"integrity_failures": 0}),
        StepResult(E.ENV_DETECTED, changes={"terminal_reason": "x"}),
        StepResult(E.ENV_DETECTED, changes={"budget": BudgetState()}),
        StepResult(E.ENV_DETECTED, changes={"step_id": 3}),
    ],
    ids=str,
)
def test_a_handler_stays_in_its_lane(world: World, step: Any) -> None:
    run_id = go(world.start())
    world.on(S.CLONED, step)
    assert go(world.driver().drive(run_id)) is S.END_ERROR
    assert world.states() == ["INIT", "CLONED", "END_ERROR"]
    assert world.run.terminal_reason


def test_step_result_rules() -> None:
    with pytest.raises(ValueError, match="category goes with ESCALATE"):
        StepResult(E.ESCALATE, "stuck")
    with pytest.raises(ValueError, match="category goes with ESCALATE"):
        StepResult(E.CLONED, category=FailureCategory.NO_PROGRESS)
    with pytest.raises(ValueError, match="needs a reason"):
        StepResult(E.ESCALATE, category=FailureCategory.NO_PROGRESS)
    with pytest.raises(ValueError, match="needs a reason"):
        StepResult(E.BASELINE_RED)


def test_a_handler_records_progress_and_its_unit_ends_with_it(world: World) -> None:
    async def repair(ctx: Ctx) -> StepResult:
        first = ctx.budget.start_attempt(StepId("s1")).n
        ctx.checkpoint(step_id="s1", attempt_n=first, attempt_id="att-1")
        ctx.checkpoint(completed_calls=("llm-1",))
        assert ctx.last.attempt_id == "att-1"  # still the same unit
        second = ctx.budget.start_attempt(StepId("s1")).n
        ctx.checkpoint(
            attempt_n=second, attempt_id="att-2", latest_snapshot_ref="refs/mpilot/attempt/1"
        )
        assert ctx.last.completed_calls == ()  # those were the first attempt's
        ctx.checkpoint(completed_calls=("llm-2",))
        with pytest.raises(ValueError, match="not a handler's to set: status"):
            ctx.checkpoint(status=S.REVIEW)
        ctx.checkpoint(step_id="s2")
        last = ctx.last
        assert (last.attempt_n, last.attempt_id, last.completed_calls) == (None, None, ())
        return StepResult(E.VERIFY_GREEN)

    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, repair)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.last.step_id is None
    assert world.last.latest_snapshot_ref == "refs/mpilot/attempt/1"  # belongs to the run


# ---------------------------------------------------------------- endings


def test_a_red_baseline(world: World) -> None:
    run_id = go(world.start())
    world.on(S.ENV_DETECTED, StepResult(E.BASELINE_RED, "3 tests fail before any change"))
    assert go(world.driver().drive(run_id)) is S.END_BASELINE_RED
    assert world.run.terminal_reason == "3 tests fail before any change"


def test_an_error_ends_the_run_with_its_reason(world: World) -> None:
    run_id = go(world.start())
    world.on(S.CLONED, KeyError("boom"))
    assert go(world.driver().drive(run_id)) is S.END_ERROR
    assert world.run.terminal_reason == "KeyError: 'boom'"
    assert world.run.input_error is False
    assert exit_code_for(world.run.status, input_error=world.run.input_error) is ExitCode.FAILED


def test_an_input_error_exits_2(world: World) -> None:
    run_id = go(world.start())
    world.on(S.INIT, InputError("no such repository"))
    assert go(world.driver().drive(run_id)) is S.END_ERROR
    run = world.run
    assert run.terminal_reason == "no such repository"
    assert run.input_error is True
    assert exit_code_for(run.status, input_error=run.input_error) is ExitCode.INPUT_ERROR


def test_a_long_reason_is_cut(world: World) -> None:
    run_id = go(world.start())
    world.on(S.CLONED, RuntimeError("x" * 9000))
    go(world.driver().drive(run_id))
    assert len(world.run.terminal_reason or "") == 2000


def test_an_escalation_keeps_its_cause_for_the_report(world: World) -> None:
    seen = []

    async def report(ctx: Ctx) -> StepResult:
        seen.append(ctx.last.escalation)
        return StepResult(E.REPORT_WRITTEN)

    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, StepResult(E.ESCALATE, "stuck", FailureCategory.NO_PROGRESS))
    world.on(S.ESCALATED, report)
    assert go(world.driver().drive(run_id)) is S.END_ESCALATED
    [cause] = seen
    assert cause is not None
    assert (cause.category, cause.reason) == (FailureCategory.NO_PROGRESS, "stuck")
    assert world.run.terminal_reason == "NO_PROGRESS: stuck"


def test_the_attempt_cap_escalates(world: World) -> None:
    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, AttemptCapError("6 attempts on s1"))
    assert go(world.driver().drive(run_id)) is S.END_ESCALATED
    assert world.run.terminal_reason == "BUDGET_EXHAUSTED: 6 attempts on s1"


def test_a_spent_budget_ends_the_run(world: World) -> None:
    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, BudgetExceededError("no turns left"))
    assert go(world.driver().drive(run_id)) is S.END_BUDGET_EXCEEDED
    assert world.run.terminal_reason == "no turns left"


def test_one_failed_gate_goes_back_and_a_second_gives_up(world: World) -> None:
    run_id = go(world.start())
    world.on(S.INTEGRITY_CHECK, E.INTEGRITY_FAILED, E.INTEGRITY_PASSED)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.log.count(S.REPAIR_LOOP) == 2

    run_id = go(world.start())
    world.on(S.INTEGRITY_CHECK, E.INTEGRITY_FAILED, StepResult(E.INTEGRITY_FAILED, "a test went"))
    assert go(world.driver().drive(run_id)) is S.END_ESCALATED
    assert world.run.terminal_reason == "INTEGRITY_BLOCKED: a test went"
    assert world.last.integrity_failures == 2


def test_one_revision_goes_back_and_a_second_gives_up(world: World) -> None:
    run_id = go(world.start())
    world.on(S.REVIEW, E.CRITIC_REVISE, E.PR_OPENED)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.last.critic_revisions == 1

    run_id = go(world.start())
    world.on(S.REVIEW, E.CRITIC_REVISE)
    assert go(world.driver().drive(run_id)) is S.END_ESCALATED
    assert (world.run.terminal_reason or "").startswith("CRITIC_REJECTED")


# ---------------------------------------------------------------- the time cap


async def out_of_time(ctx: Ctx) -> StepResult:
    budget = ctx.budget
    assert isinstance(budget, SimpleBudget)
    budget.advance(10_000)
    await asyncio.sleep(0.2)  # several beats
    return StepResult(HAPPY[ctx.state])


def test_the_time_cap_stops_work_at_hand(world: World) -> None:
    run_id = go(world.start())

    async def slow(ctx: Ctx) -> StepResult:
        await out_of_time(ctx)
        return await forever(ctx)

    world.on(S.REPAIR_LOOP, slow)
    assert go(world.driver().drive(run_id)) is S.END_BUDGET_EXCEEDED
    assert world.run.terminal_reason == "time cap crossed"


def test_the_time_cap_is_checked_before_work_starts(world: World) -> None:
    async def spend(ctx: Ctx) -> StepResult:
        budget = ctx.budget
        assert isinstance(budget, SimpleBudget)
        budget.advance(10_000)
        return StepResult(HAPPY[ctx.state])

    run_id = go(world.start())
    world.on(S.CLONED, spend)
    assert go(world.driver().drive(run_id)) is S.END_BUDGET_EXCEEDED
    assert S.ENV_DETECTED not in world.log


def test_no_time_cap_once_the_pr_is_open(world: World) -> None:
    run_id = go(world.start())
    world.on(S.PR_OPENED, out_of_time)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS


def test_no_time_cap_while_the_report_is_written(world: World) -> None:
    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, StepResult(E.ESCALATE, "stuck", FailureCategory.NO_PROGRESS))
    world.on(S.ESCALATED, out_of_time)
    assert go(world.driver().drive(run_id)) is S.END_ESCALATED


# ---------------------------------------------------------------- cancel


@pytest.mark.parametrize("state", [S.CLONED, S.REPAIR_LOOP, S.PR_OPENED])
def test_a_cancel_from_another_process_stops_a_long_tool_call(
    two: tuple[World, RunStore], state: S
) -> None:
    world, other = two
    cleaned = []

    async def tool_call(ctx: Ctx) -> StepResult:
        try:
            return await forever(ctx)
        finally:
            await asyncio.sleep(0.02)
            cleaned.append(world.log.count("close"))

    async def scenario() -> S:
        run_id = await world.start()
        world.on(state, tool_call)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: state in world.log)
        await world.driver(store=other).cancel(run_id)  # returns once it is applied
        assert other.get_run(run_id).status is S.END_CANCELLED
        return await driving

    assert go(scenario()) is S.END_CANCELLED
    assert cleaned == [0]  # the work ended before the sandbox was removed
    assert world.at_close == [(state, True)]
    assert world.log.count("reap") == 1  # by the driver, not by the process that asked


def test_a_cancel_during_an_approval_wait(two: tuple[World, RunStore]) -> None:
    world, other = two

    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL)
        await world.driver(store=other).cancel(run_id)
        return await driving

    assert go(scenario()) is S.END_CANCELLED
    assert S.PLANNED not in world.log
    assert world.budgets[0].paused is False


def test_a_cancel_without_a_driver_is_applied_here(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        await world.driver().cancel(run_id)
        await world.driver().cancel(run_id)  # and again: nothing to do

    go(scenario())
    assert world.run.status is S.END_CANCELLED
    assert world.run.terminal_reason == "cancelled"
    assert world.log == ["reap", "close"]


def test_a_cancel_between_the_work_and_its_checkpoint_keeps_the_rows(world: World) -> None:
    async def work(ctx: Ctx) -> StepResult:
        world.store.request_cancel(ctx.run_id, reason="changed my mind")
        note = MigrationNote(run_id=ctx.run_id, key="convention", text="tabs")
        return StepResult(E.BASELINE_GREEN, rows=[note])

    run_id = go(world.start())
    world.on(S.ENV_DETECTED, work)
    assert go(world.driver().drive(run_id)) is S.END_CANCELLED
    assert world.run.terminal_reason == "changed my mind"
    assert len(world.store.rows(run_id, MigrationNote)) == 1


def test_work_that_will_not_stop_is_left_behind(world: World) -> None:
    async def stubborn(ctx: Ctx) -> StepResult:
        world.store.request_cancel(ctx.run_id)
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                world.log.append("ignored")
        return StepResult(E.ENV_DETECTED)

    run_id = go(world.start())
    world.on(S.CLONED, stubborn)
    began = time.monotonic()

    async def scenario() -> tuple[S, float]:
        status = await world.driver().drive(run_id)
        return status, time.monotonic() - began

    status, took = go(scenario())
    assert status is S.END_CANCELLED
    assert took < 1.4


# ---------------------------------------------------------------- approval (CP-1)


def test_an_approval_from_another_process(two: tuple[World, RunStore]) -> None:
    world, other = two

    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL)
        assert S.PLANNED not in world.log  # the bump did not start
        [asking] = [e for e in other.events(run_id) if e.kind is EventKind.APPROVAL_REQUESTED]
        [plan] = other.rows(run_id, d.Plan)
        assert asking.data == {"plan_id": plan.id, "plan_digest": plan.digest}
        await world.driver(store=other).decide_plan(run_id, approve=True, reason=None)
        return await driving

    assert go(scenario()) is S.END_SUCCESS
    [plan] = world.store.rows(world.run.id, d.Plan)
    assert plan.approved is True
    assert world.log.count(S.PLANNED) == 1
    wanted = [s.value for s in HAPPY_PATH]
    at = wanted.index(S.PLANNED) + 1
    assert world.states() == [*wanted[:at], "AWAITING_APPROVAL", "PLANNED", *wanted[at:]]


def test_a_rejection_ends_the_run(world: World) -> None:
    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL)
        await world.driver().decide_plan(run_id, approve=False, reason="too risky")
        return await driving

    assert go(scenario()) is S.END_REJECTED
    assert world.run.terminal_reason == "too risky"
    [plan] = world.store.rows(world.run.id, d.Plan)
    assert plan.approved is False


@pytest.mark.parametrize("approve", [True, False])
def test_a_decision_without_a_driver_is_applied_here(world: World, approve: bool) -> None:
    async def scenario() -> None:
        run_id = await world.start(approve_plan=True)
        stopped = await world.driver(wait_for_approval=False).drive(run_id)
        assert stopped is S.AWAITING_APPROVAL
        lease = world.store.current_lease(run_id)
        assert lease is None or lease.released_at is not None
        assert world.log.count("close") == 1  # no sandbox waits for a human
        await world.driver().decide_plan(run_id, approve=approve, reason=None)

    go(scenario())
    assert world.run.status is (S.END_SUCCESS if approve else S.END_REJECTED)


def test_a_decision_needs_a_question(world: World) -> None:
    run_id = go(world.start(approve_plan=True))
    with pytest.raises(StoreError):
        go(world.driver().decide_plan(run_id, approve=True, reason=None))
    assert world.log == []


def test_waiting_for_a_human_costs_no_time(world: World) -> None:
    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL and world.budgets[0].paused)
        world.budgets[0].advance(10_000)  # far over the cap, and not counted
        await asyncio.sleep(0.05)
        await world.driver().decide_plan(run_id, approve=True, reason=None)
        return await driving

    assert go(scenario()) is S.END_SUCCESS
    assert world.budgets[0].paused is False
    assert world.last.budget.active_seconds == 0


# ---------------------------------------------------------------- the usage limit (FR-21)


def test_a_usage_limit_pauses_and_a_resume_goes_on(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.REPAIR_LOOP, UsageLimitError("resets at 5pm"), E.VERIFY_GREEN)
        assert await world.driver().drive(run_id) is S.PAUSED_LIMIT
        run = world.run
        assert (run.status, run.paused_at_state) == (S.PAUSED_LIMIT, S.REPAIR_LOOP)
        assert (world.last.export_dir, world.last.export_digest) == ("/exports/1", "e" * 64)
        assert world.log[-2:] == ["export", "close"]
        world.log.clear()
        assert await world.driver().resume(run_id) is S.END_SUCCESS

    go(scenario())
    assert world.log[:3] == ["reap", "restore", "REPAIR_LOOP"]
    assert world.restored[-1].export_dir == "/exports/1"
    assert world.last.export_dir is None
    assert world.states().count("PAUSED_LIMIT") == 1


@pytest.mark.parametrize("state", [s for s in HAPPY if s is not S.ESCALATED])
def test_a_run_may_pause_in_any_state(world: World, state: S) -> None:
    async def scenario() -> S:
        run_id = await world.start()
        world.on(state, UsageLimitError("later"), HAPPY[state])
        if state is S.ANALYZED:  # its handler stores the plan

            async def plan(ctx: Ctx) -> StepResult:
                ctx.put(sample(d.Plan, run_id=ctx.run_id, approved=None))
                return StepResult(E.PLANNED)

            world.on(state, UsageLimitError("later"), plan)
        assert await world.driver().drive(run_id) is S.PAUSED_LIMIT
        return await world.driver().resume(run_id)

    assert go(scenario()) is S.END_SUCCESS


def test_a_pause_while_the_report_is_written_keeps_the_cause(world: World) -> None:
    async def scenario() -> S:
        run_id = await world.start()
        world.on(S.REPAIR_LOOP, StepResult(E.ESCALATE, "stuck", FailureCategory.NO_PROGRESS))
        world.on(S.ESCALATED, UsageLimitError("later"), E.REPORT_WRITTEN)
        assert await world.driver().drive(run_id) is S.PAUSED_LIMIT
        return await world.driver().resume(run_id)

    assert go(scenario()) is S.END_ESCALATED
    assert world.run.terminal_reason == "NO_PROGRESS: stuck"


def test_a_failed_export_does_not_end_the_run(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.REPAIR_LOOP, UsageLimitError("resets at 5pm"), E.VERIFY_GREEN)
        world.broken = {"export"}
        with pytest.raises(OSError, match="export failed"):
            await world.driver().drive(run_id)
        assert world.run.status is S.REPAIR_LOOP
        world.broken = set()
        assert await world.driver().resume(run_id) is S.END_SUCCESS

    go(scenario())


# ---------------------------------------------------------------- crashes and take-overs


def test_a_killed_driver_is_taken_over_from_its_checkpoint(tmp_path: Path) -> None:
    """NFR-4, with a real process and SIGKILL: nothing it finished is done again."""
    path = tmp_path / "mpilot.db"
    store = SqliteRunStore.open(path)
    world = World(store)
    run_id = go(world.start())
    marker = tmp_path / "reached"
    child = subprocess.Popen(  # noqa: S603  (fixed argv, test only)
        [sys.executable, __file__, str(path), run_id, str(marker)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        end = time.monotonic() + 30
        while not marker.exists() and time.monotonic() < end:
            assert child.poll() is None
            time.sleep(0.02)
        assert marker.exists()
        with pytest.raises(LeaseHeldError):  # alive: nobody else may drive
            go(world.driver().resume(run_id))
        time.sleep(1.5 * TTL)  # it renews: still held long after the first TTL
        with pytest.raises(LeaseHeldError):
            go(world.driver().resume(run_id))
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()

    left = store.latest_checkpoint(run_id)
    assert left is not None
    assert left.status is S.REPAIR_LOOP
    assert left.step_id == "s1"

    async def resume() -> S:
        while True:
            try:
                return await world.driver().resume(run_id)
            except LeaseHeldError:
                await asyncio.sleep(0.05)

    assert go(resume()) is S.END_SUCCESS
    assert world.log[:3] == ["reap", "restore", "REPAIR_LOOP"]
    assert S.BUMPED not in world.log
    assert world.restored[0].latest_snapshot_ref == "refs/mpilot/attempt/1"
    assert world.last.restore_epoch == left.restore_epoch + 1
    assert world.states() == [s.value for s in HAPPY_PATH]  # no state twice
    store.close()


def test_a_cancel_reaches_a_run_whose_driver_died(two: tuple[World, RunStore]) -> None:
    world, other = two

    async def scenario() -> None:
        run_id = await world.start()
        world.store.acquire_lease(run_id, "a process that died", ttl_s=0.3)
        await world.driver(store=other).cancel(run_id)

    go(scenario())
    assert world.run.status is S.END_CANCELLED


@pytest.mark.parametrize("kind", ["memory", "sqlite"])
def test_the_lease_outlives_long_work_and_long_waits(kind: str, tmp_path: Path) -> None:
    """On a clock moved by hand: how busy the computer is makes no difference."""
    clock = FakeClock()
    store = (
        MemoryStore(clock=clock)
        if kind == "memory"
        else SqliteRunStore.open(tmp_path / "mpilot.db", clock)
    )
    world = World(store)

    async def slow(ctx: Ctx) -> StepResult:
        def renewed() -> bool:
            lease = store.current_lease(ctx.run_id)
            return lease is not None and lease.expires_at == clock.now() + timedelta(seconds=60)

        for _ in range(8):  # more than three times as long as the lease
            clock.advance(25)
            await until(renewed)
        return StepResult(E.ENV_DETECTED)

    budgets = BUDGETS.model_copy(update={"minutes_cap": 60})
    run_id = go(world.start(budgets=budgets))
    world.on(S.CLONED, slow)
    assert go(world.driver(lease_ttl_s=60, clock=clock).drive(run_id)) is S.END_SUCCESS
    if isinstance(store, SqliteRunStore):
        store.close()


def test_a_driver_that_lost_its_lease_writes_nothing(two: tuple[World, RunStore]) -> None:
    world, other = two

    async def stall(ctx: Ctx) -> StepResult:
        # The whole process stops for longer than the lease (a laptop lid), and another takes over.
        def take_over() -> None:
            time.sleep(TTL * 1.3)
            other.acquire_lease(ctx.run_id, "another process", ttl_s=60)

        thread = threading.Thread(target=take_over)
        thread.start()
        thread.join()  # blocks the loop: no heartbeat
        return await forever(ctx)

    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.CLONED, stall)
        with pytest.raises(LeaseLostError):
            await world.driver().drive(run_id)

    world.broken = {"close"}  # even then it must not reap: the containers may be the other's
    go(scenario())
    assert world.log == ["reap", "INIT", "CLONED", "close"]
    assert world.run.status is S.CLONED
    lease = other.current_lease(world.run.id)
    assert lease is not None
    assert lease.holder == "another process"
    assert lease.released_at is None


def test_an_interrupted_driver_leaves_the_run_resumable(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.BUMPED, forever)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: S.BUMPED in world.log)
        driving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await driving
        assert world.at_close == [(S.BUMPED, True)]
        assert world.run.status is S.BUMPED
        world.on(S.BUMPED, E.CODEMODS_APPLIED)
        assert await world.driver().resume(run_id) is S.END_SUCCESS  # no wait for the lease

    go(scenario())


@pytest.mark.parametrize("what", ["reap", "restore"])
def test_a_failed_take_over_does_not_end_the_run(world: World, what: str) -> None:
    async def scenario() -> None:
        run_id = await world.start(approve_plan=True)
        await world.driver(wait_for_approval=False).drive(run_id)
        world.store.request_plan_decision(run_id, approve=True)
        world.broken = {what}
        with pytest.raises(OSError, match=f"{what} failed"):
            await world.driver().resume(run_id)
        assert not world.run.status.is_terminal
        assert S.PLANNED not in world.log  # no work on a workspace in an unknown state
        world.broken = set()
        assert await world.driver().resume(run_id) is S.END_SUCCESS

    go(scenario())


# ---------------------------------------------------------------- teardown trouble


def test_a_failed_close_falls_back_to_reaping(world: World) -> None:
    run_id = go(world.start())
    world.broken = {"close"}
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.log[-2:] == ["close", "reap"]
    assert world.run.terminal_reason is None


def test_a_close_that_cancels_itself_is_a_failed_close(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def close(bench: FakeBench) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(FakeBench, "close", close)
    run_id = go(world.start())
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.log[-1] == "reap"


def test_a_sandbox_left_behind_is_reported(world: World) -> None:
    async def finish(ctx: Ctx) -> StepResult:
        world.broken = {"close", "reap"}
        return StepResult(E.FINISHED)

    run_id = go(world.start())
    world.on(S.PR_OPENED, finish)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert "may still be running: reap failed" in (world.run.terminal_reason or "")


def test_an_interrupted_teardown_is_done_again(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        closing = world.close_gate = asyncio.Event()
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: "close" in world.log)
        closing.set()
        driving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await driving

    go(scenario())
    assert world.log.count("close") == 2
    assert world.run.status is S.PR_OPENED  # resumable: the ending was not written


def test_only_the_first_handler_after_a_resume_is_told(world: World) -> None:
    told = []

    async def work(ctx: Ctx) -> StepResult:
        told.append(ctx.resumed is not None)
        return StepResult(HAPPY[ctx.state])

    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.BUMPED, UsageLimitError("later"), work)
        world.on(S.CODEMODS_APPLIED, work)
        await world.driver().drive(run_id)
        await world.driver().resume(run_id)

    go(scenario())
    assert told == [True, False]


# ---------------------------------------------------------------- the lease watch


class CountingStore(MemoryStore):
    renewals = 0

    def renew_lease(self, lease: Lease, *, ttl_s: float) -> Renewal:
        self.renewals += 1
        return super().renew_lease(lease, ttl_s=ttl_s)


def watching(store: MemoryStore, ttl_s: float = 60) -> tuple[LeaseWatch, Lease]:
    run_id = go(World(store).start())
    lease = store.acquire_lease(run_id, "driver", ttl_s=ttl_s)
    return LeaseWatch(store, lease, clock=SystemClock(), ttl_s=ttl_s, poll_s=POLL), lease


@pytest.mark.parametrize("lost", [True, False])
def test_no_work_starts_once_the_run_is_lost_or_cancelled(lost: bool) -> None:
    """The heartbeat noticed it while nothing was running."""
    store = MemoryStore(clock=SystemClock())
    watch, lease = watching(store, ttl_s=0.15)  # a renewal, which notices, every 0.05 s
    started = []

    async def work() -> None:
        started.append(1)

    async def scenario() -> None:
        async with watch:
            if lost:
                store.release_lease(lease)
            else:
                store.request_cancel(lease.run_id)
            await asyncio.sleep(0.1)
            await watch.run(work)

    with pytest.raises(LeaseLostError if lost else CancelRequestedError):
        go(scenario())
    assert started == []


def test_the_store_is_asked_whose_lease_it_is() -> None:
    store = MemoryStore(clock=SystemClock())
    watch, lease = watching(store)
    assert watch.still_ours()
    store.release_lease(lease)
    assert watch.lost is None  # the heartbeat has not noticed
    assert not watch.still_ours()


def test_the_lease_is_renewed_every_third_of_its_length_not_every_beat() -> None:
    store = CountingStore(clock=SystemClock())
    watch, _ = watching(store, ttl_s=0.6)

    async def scenario() -> None:
        async with watch:
            await asyncio.sleep(0.9)

    go(scenario())
    assert 3 <= store.renewals <= 6


# ---------------------------------------------------------------- rows nobody folded in


def denied(ctx: Ctx, id: str, attempt_id: str | None = None) -> d.ToolCall:
    return sample(
        d.ToolCall,
        id=ToolCallId(id),
        run_id=ctx.run_id,
        attempt_id=attempt_id,
        policy_decision=d.PolicyDecision.DENY,
    )


@pytest.mark.parametrize("how", ["with the step", "before an escalation", "before a new attempt"])
def test_leaving_an_attempt_folds_its_rows_in(world: World, how: str) -> None:
    """Rows after the marks belong to the current unit (`resume_point`): a state change that left
    some behind would make every later resume fail."""

    async def repair(ctx: Ctx) -> StepResult:
        n = ctx.budget.start_attempt(StepId("s1")).n
        ctx.checkpoint(step_id="s1", attempt_n=n, attempt_id="att-1")
        ctx.append(denied(ctx, f"{ctx.run_id}-1", "att-1"))
        if how == "before an escalation":
            raise AttemptCapError("6 attempts on s1")
        last = denied(ctx, f"{ctx.run_id}-2", "att-1")
        if how == "before a new attempt":
            n = ctx.budget.start_attempt(StepId("s1")).n
            ctx.checkpoint(rows=[last], attempt_n=n, attempt_id="att-2")
            return await forever(ctx)
        return StepResult(E.VERIFY_GREEN, rows=[last])

    stop = {
        "with the step": S.INTEGRITY_CHECK,
        "before an escalation": S.ESCALATED,
        "before a new attempt": S.REPAIR_LOOP,
    }[how]

    async def scenario() -> S:
        run_id = await world.start()
        world.on(stop, forever)
        world.on(S.REPAIR_LOOP, repair)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: stop in world.log and world.last.routing != {})
        driving.cancel()
        await asyncio.wait({driving})
        rows = 1 if how == "before an escalation" else 2
        assert world.last.routing["step/s1"].policy_denials == rows
        assert world.last.last_tool_call_id == f"{run_id}-{rows}"
        world.on(stop, HAPPY[stop])
        return await world.driver().resume(run_id)

    assert go(scenario()) is (S.END_ESCALATED if stop is S.ESCALATED else S.END_SUCCESS)


def test_rows_the_handler_folded_in_itself_count_once(world: World) -> None:
    async def repair(ctx: Ctx) -> StepResult:
        ctx.checkpoint(step_id="s1")
        row = denied(ctx, f"{ctx.run_id}-1")
        counters = RoutingCounters(schema_invalid=1).after_tool_call(row)
        folded = {"routing": {"step/s1": counters}, "last_tool_call_id": row.id}
        return StepResult(E.VERIFY_GREEN, rows=[row], changes=folded)

    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, repair)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    counters = world.last.routing["step/s1"]
    assert (counters.policy_denials, counters.schema_invalid) == (1, 1)


def test_a_role_call_returned_with_the_step_is_folded_in_too() -> None:
    world = World(MemoryStore(clock=SystemClock()))

    async def analyze(ctx: Ctx) -> StepResult:
        call = sample(d.LLMCall, run_id=ctx.run_id, step_id=None, attempt_id=None)
        return StepResult(E.ANALYZED, rows=[call])

    run_id = go(world.start())
    world.on(S.BASELINE_OK, analyze)
    assert go(world.driver().drive(run_id)) is S.END_SUCCESS
    assert world.last.last_llm_call_id == sample(d.LLMCall).id
    assert "phase/BASELINE_OK" in world.last.routing


def test_a_cancel_works_when_the_rows_make_no_sense(world: World) -> None:
    async def repair(ctx: Ctx) -> StepResult:
        ctx.append(denied(ctx, f"{ctx.run_id}-1", "att-unknown"))
        return await forever(ctx)

    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.REPAIR_LOOP, repair)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: len(world.store.rows(run_id, d.ToolCall)) == 1)
        driving.cancel()
        await asyncio.wait({driving})
        with pytest.raises(ValueError, match="another attempt"):
            await world.driver().resume(run_id)  # not guessed at
        await world.driver().cancel(run_id)

    go(scenario())
    assert world.run.status is S.END_CANCELLED


# ---------------------------------------------------------------- a database that is busy


class FlakyStore(MemoryStore):
    """`failing` names methods that raise, as SQLite does when it is locked."""

    failing: frozenset[str] = frozenset()

    def control(self, run_id: RunId) -> RunControl:
        if "control" in self.failing:
            raise OSError("database is locked")
        return super().control(run_id)

    def append_event(self, *args: Any, **kwargs: Any) -> RunEventRecord:
        if "append_event" in self.failing:
            raise OSError("database is locked")
        return super().append_event(*args, **kwargs)


def test_a_busy_database_does_not_end_a_run_that_waits() -> None:
    store = FlakyStore(clock=SystemClock())
    world = World(store)

    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        store.failing = frozenset({"append_event"})  # the announcement is lost, the run is not
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL and world.budgets[0].paused)
        store.failing = frozenset({"control"})
        await asyncio.sleep(0.1)
        store.failing = frozenset()
        await world.driver().decide_plan(run_id, approve=True, reason=None)
        return await driving

    assert go(scenario()) is S.END_SUCCESS


def test_the_same_decision_can_be_given_again(world: World) -> None:
    """It was recorded, but applying it failed."""

    async def scenario() -> None:
        run_id = await world.start(approve_plan=True)
        await world.driver(wait_for_approval=False).drive(run_id)
        world.broken = {"reap"}
        with pytest.raises(OSError, match="reap failed"):
            await world.driver().decide_plan(run_id, approve=True, reason=None)
        world.broken = set()
        with pytest.raises(StoreError, match="already decided"):
            await world.driver().decide_plan(run_id, approve=False, reason=None)
        await world.driver().decide_plan(run_id, approve=True, reason=None)

    go(scenario())
    assert world.run.status is S.END_SUCCESS


# ---------------------------------------------------------------- the rest of the review


def test_a_teardown_that_hangs_does_not_hang_the_run(world: World) -> None:
    run_id = go(world.start())
    world.close_gate = asyncio.Event()  # never set
    assert go(world.driver(teardown_s=0.1).drive(run_id)) is S.END_SUCCESS
    assert world.log[-2:] == ["close", "reap"]


def test_a_teardown_that_ignores_being_stopped_is_left(world: World) -> None:
    run_id = go(world.start())
    world.stubborn_close = True

    async def scenario() -> tuple[S, float]:
        began = time.monotonic()
        status = await world.driver(teardown_s=0.1, grace_s=0.1).drive(run_id)
        return status, time.monotonic() - began

    status, took = go(scenario())
    assert status is S.END_SUCCESS
    assert took < 1.4


def test_a_take_over_that_hangs_gives_up(world: World) -> None:
    run_id = go(world.start())
    world.reap_gate = asyncio.Event()  # never set

    async def scenario() -> None:
        with pytest.raises(TimeoutError, match=r"removing earlier containers took over 0\.1 s"):
            await world.driver(teardown_s=0.1).drive(run_id)
        assert world.log == ["reap", "reap stopped", "close"]  # before the lease is given up

    go(scenario())
    assert world.run.status is S.INIT


def test_an_unapproved_run_stopped_in_planned_asks_when_it_resumes(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start(approve_plan=True)
        lease = world.store.acquire_lease(run_id, "a process that died", ttl_s=60)
        world.store.checkpoint(
            Checkpoint(run_id=run_id, seq=0, at=SystemClock().now(), status=S.PLANNED), lease=lease
        )
        world.store.put(sample(d.Plan, run_id=run_id, approved=None), lease=lease)
        world.store.release_lease(lease)
        stopped = await world.driver(wait_for_approval=False).resume(run_id)
        assert stopped is S.AWAITING_APPROVAL

    go(scenario())
    assert S.PLANNED not in world.log


def test_a_run_over_its_time_may_still_wait_for_its_answer(world: World) -> None:
    async def slow_plan(ctx: Ctx) -> StepResult:
        ctx.put(sample(d.Plan, run_id=ctx.run_id, approved=None))
        budget = ctx.budget
        assert isinstance(budget, SimpleBudget)
        budget.advance(10_000)
        return StepResult(E.PLANNED)

    async def scenario() -> S:
        run_id = await world.start(approve_plan=True)
        world.on(S.ANALYZED, slow_plan)
        driving = asyncio.create_task(world.driver().drive(run_id))
        await until(lambda: world.run.status is S.AWAITING_APPROVAL)
        await asyncio.sleep(0.05)
        assert world.run.status is S.AWAITING_APPROVAL
        await world.driver().decide_plan(run_id, approve=False, reason=None)
        return await driving

    assert go(scenario()) is S.END_REJECTED


def test_a_paused_run_can_be_cancelled(world: World) -> None:
    async def scenario() -> None:
        run_id = await world.start()
        world.on(S.REPAIR_LOOP, UsageLimitError("later"))
        assert await world.driver().drive(run_id) is S.PAUSED_LIMIT
        await world.driver().cancel(run_id)

    go(scenario())
    assert world.run.status is S.END_CANCELLED
    assert "restore" not in world.log


@pytest.mark.parametrize(
    ("errors", "ends"),
    [
        ([UsageLimitError("a"), UsageLimitError("b")], S.PAUSED_LIMIT),
        ([UsageLimitError("a"), KeyError("b")], S.END_ERROR),
    ],
)
def test_errors_of_parallel_calls(world: World, errors: list[Exception], ends: S) -> None:
    """What an `asyncio.TaskGroup` in a handler raises."""
    run_id = go(world.start())
    world.on(S.REPAIR_LOOP, ExceptionGroup("parallel calls", errors))
    assert go(world.driver().drive(run_id)) is ends


# ---------------------------------------------------------------- the process that gets killed


def _child(path: str, run_id: str, marker: str) -> None:
    world = World(SqliteRunStore.open(Path(path)))

    async def hang(ctx: Ctx) -> StepResult:
        ctx.budget.start_attempt(StepId("s1"))
        ctx.checkpoint(step_id="s1", latest_snapshot_ref="refs/mpilot/attempt/1")
        Path(marker).touch()
        return await forever(ctx)

    world.on(S.REPAIR_LOOP, hang)
    asyncio.run(world.driver().drive(RunId(run_id)))


if __name__ == "__main__":
    _child(*sys.argv[1:])
