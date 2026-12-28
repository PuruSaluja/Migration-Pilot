"""P3-05a: the durable event log and the bus over it (SPEC §10.1, §13.1 `logs --follow`)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from test_coordination import RUN, T0, TTL, state
from test_store import run, tool_call

from mpilot.core.clock import FakeClock
from mpilot.core.errors import CancelRequestedError, LeaseLostError, StoreError
from mpilot.core.types import RunId
from mpilot.core.types import RunStatus as S
from mpilot.models.coordination import Lease
from mpilot.models.store import SqliteRunStore
from mpilot.orchestrator.base import EventBus, EventKind, RunEventRecord, RunStore
from mpilot.orchestrator.events import StoreEventBus
from mpilot.testing.infra_doubles import MemoryStore

LOG = EventKind.LOG


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path, clock: FakeClock) -> Iterator[RunStore]:
    if request.param == "memory":
        yield MemoryStore(clock=clock)
        return
    real = SqliteRunStore.open(tmp_path / "mpilot.db", clock)
    yield real
    real.close()


@pytest.fixture
def held(store: RunStore) -> Lease:
    store.create_run(run(status=S.INIT))
    return store.acquire_lease(RUN, "driver", ttl_s=TTL)


def seqs(events: object) -> list[int]:
    return [e.seq for e in events]  # type: ignore[attr-defined]


# ---------------------------------------------------------------- the log


def test_events_are_numbered_without_gaps_and_kept_in_order(
    store: RunStore, held: Lease, clock: FakeClock
) -> None:
    first = store.append_event(RUN, LOG, {"msg": "a", "n": [1, {"x": None}]}, lease=held)
    clock.advance(5)
    second = store.append_event(RUN, EventKind.VERIFY, {}, lease=held)
    assert (first.seq, second.seq) == (1, 2)
    assert (second.at - first.at).total_seconds() == 5
    assert store.events(RUN) == [first, second]
    assert store.events(RUN, after_seq=1) == [second]
    assert store.events(RUN, after_seq=2) == []
    assert store.events(RUN, limit=1) == [first]


def test_event_data_is_json_in_both_stores(store: RunStore, held: Lease) -> None:
    made = store.append_event(RUN, LOG, {"at": T0, "ids": ("a", "b"), "n": 1}, lease=held)
    assert made.data == {"at": "2026-01-01T00:00:00Z", "ids": ["a", "b"], "n": 1}
    assert store.events(RUN) == [made]
    for bad in (object(), float("nan")):
        with pytest.raises(StoreError, match="JSON"):
            store.append_event(RUN, LOG, {"x": bad}, lease=held)
    assert store.events(RUN) == [made]


def test_each_run_has_its_own_numbers(store: RunStore, held: Lease) -> None:
    other = RunId("run-000000000002")
    store.create_run(run(id=other, status=S.INIT))
    theirs = store.acquire_lease(other, "driver", ttl_s=TTL)
    store.append_event(RUN, LOG, {}, lease=held)
    assert store.append_event(other, LOG, {}, lease=theirs).seq == 1
    assert seqs(store.events(RUN)) == [1]


def test_only_the_driver_publishes(store: RunStore, held: Lease, clock: FakeClock) -> None:
    clock.advance(TTL + 1)
    store.acquire_lease(RUN, "successor", ttl_s=TTL)
    with pytest.raises(LeaseLostError):
        store.append_event(RUN, LOG, {"msg": "from the dead"}, lease=held)
    assert store.events(RUN) == []


def test_an_unknown_run_has_no_log(store: RunStore) -> None:
    with pytest.raises(KeyError):
        store.events(RunId("run-unknown"))
    with pytest.raises(KeyError):
        StoreEventBus(store).subscribe(RunId("run-unknown"))


def test_event_seq_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        RunEventRecord(run_id=RUN, seq=0, at=T0, kind=LOG)


# ---------------------------------------------------------------- state changes


def test_a_checkpoint_logs_the_state_change_it_makes(store: RunStore, held: Lease) -> None:
    store.checkpoint(state(1, S.CLONED), lease=held)
    store.checkpoint(state(2, S.CLONED), lease=held)  # no change, no event
    store.checkpoint(state(3, S.PAUSED_LIMIT, paused_at_state=S.CLONED), lease=held)
    store.checkpoint(state(4, S.CLONED), lease=held)
    store.checkpoint(state(5, S.END_ERROR, terminal_reason="secret-ish text"), lease=held)
    events = store.events(RUN)
    assert {e.kind for e in events} == {EventKind.STATE_CHANGED}
    assert [(e.data["from"], e.data["to"]) for e in events] == [
        ("INIT", "CLONED"),
        ("CLONED", "PAUSED_LIMIT"),
        ("PAUSED_LIMIT", "CLONED"),
        ("CLONED", "END_ERROR"),
    ]
    assert seqs(events) == [1, 2, 3, 4]
    assert "secret-ish" not in str(events)  # the reason is on the run; events carry states only


def test_a_refused_checkpoint_logs_nothing(store: RunStore, held: Lease) -> None:
    with pytest.raises(StoreError):
        store.checkpoint(state(1, S.END_CANCELLED), lease=held)
    store.request_cancel(RUN)
    with pytest.raises(CancelRequestedError):
        store.checkpoint(state(1, S.CLONED), lease=held)
    assert store.events(RUN) == []


def test_a_checkpoint_the_database_refuses_logs_nothing(tmp_path: Path) -> None:
    """The event is in the checkpoint's own transaction."""
    store = SqliteRunStore.open(tmp_path / "x.db", FakeClock(T0))
    store.create_run(run(status=S.INIT))
    held = store.acquire_lease(RUN, "driver", ttl_s=TTL)
    twice = [tool_call("tc-1"), tool_call("tc-1")]
    with pytest.raises(StoreError):
        store.checkpoint(state(1, S.CLONED), lease=held, rows=twice)
    assert store.events(RUN) == []
    assert store.get_run(RUN).status is S.INIT
    store.close()


def test_state_changes_cannot_be_published_by_hand(store: RunStore, held: Lease) -> None:
    with pytest.raises(ValueError, match="checkpoint"):
        store.append_event(RUN, EventKind.STATE_CHANGED, {"to": "END_SUCCESS"}, lease=held)


# ---------------------------------------------------------------- the bus


def test_the_bus_is_an_event_bus() -> None:
    assert isinstance(StoreEventBus(MemoryStore()), EventBus)


def test_a_subscriber_replays_then_streams_until_the_run_ends(store: RunStore, held: Lease) -> None:
    bus = StoreEventBus(store, poll_s=0.001)
    for msg in "abc":
        bus.publish(RUN, LOG, {"msg": msg}, lease=held)

    async def scenario() -> list[RunEventRecord]:
        got: list[RunEventRecord] = []
        caught_up = asyncio.Event()

        async def consume() -> None:
            async for ev in bus.subscribe(RUN, after_seq=1):
                got.append(ev)
                if ev.seq == 3:
                    caught_up.set()

        task = asyncio.create_task(consume())
        await asyncio.wait_for(caught_up.wait(), 5)
        bus.publish(RUN, LOG, {"msg": "live"}, lease=held)
        store.checkpoint(state(1, S.END_ERROR), lease=held)
        await asyncio.wait_for(task, 5)  # it ends by itself
        return got

    got = asyncio.run(scenario())
    assert seqs(got) == [2, 3, 4, 5]
    assert got[-1].data["to"] == "END_ERROR"  # the ending is never missed


def test_the_last_events_are_not_lost_when_the_run_ends_between_two_reads(
    store: RunStore, held: Lease
) -> None:
    """The run ends right after the subscriber read the log and found nothing new."""

    class EndsBetweenReads:
        def __init__(self) -> None:
            self.reads = 0

        def __getattr__(self, name: str) -> object:
            return getattr(store, name)

        def events(self, run_id: RunId, *, after_seq: int = 0, limit: int = 500) -> object:
            found = store.events(run_id, after_seq=after_seq, limit=limit)
            self.reads += 1
            if self.reads == 1:
                store.append_event(RUN, LOG, {"msg": "last words"}, lease=held)
                store.checkpoint(state(1, S.END_ERROR), lease=held)
            return found

    async def scenario() -> list[int]:
        bus = StoreEventBus(EndsBetweenReads(), poll_s=0.001)  # type: ignore[arg-type]
        return [e.seq async for e in bus.subscribe(RUN)]

    assert asyncio.run(asyncio.wait_for(scenario(), 5)) == [1, 2]


def test_a_long_log_is_read_in_pages(store: RunStore, held: Lease) -> None:
    for n in range(7):
        store.append_event(RUN, LOG, {"n": n}, lease=held)
    store.checkpoint(state(1, S.END_ERROR), lease=held)

    async def scenario() -> list[int]:
        bus = StoreEventBus(store, page=3)
        return [e.seq async for e in bus.subscribe(RUN)]

    assert asyncio.run(asyncio.wait_for(scenario(), 5)) == list(range(1, 9))


def test_another_process_sees_the_events(tmp_path: Path) -> None:
    """`mpilot logs --follow` runs in its own process: a second store on the same file."""
    path = tmp_path / "shared.db"
    driver, reader = SqliteRunStore.open(path), SqliteRunStore.open(path)
    driver.create_run(run(status=S.INIT))
    held = driver.acquire_lease(RUN, "driver", ttl_s=TTL)

    async def scenario() -> list[int]:
        got: list[int] = []

        async def follow() -> None:
            async for ev in StoreEventBus(reader, poll_s=0.001).subscribe(RUN):
                got.append(ev.seq)

        task = asyncio.create_task(follow())
        await asyncio.sleep(0.01)
        StoreEventBus(driver).publish(RUN, LOG, {}, lease=held)
        await asyncio.sleep(0.01)
        driver.checkpoint(state(1, S.END_ERROR), lease=held)
        await asyncio.wait_for(task, 5)
        return got

    assert asyncio.run(scenario()) == [1, 2]
    driver.close()
    reader.close()
