"""What the driver gives a state's handler, and what the handler gives back (P3-05b, SPEC §7.4).

The driver (`machine.py`) owns the control flow: which handler runs, every state change, the
endings, pauses and approvals. A handler does one state's work through its `RunContext`, which
writes under the driver's lease, and returns the event that happened. It can record progress
within its state (NFR-4: after every tool call), but it cannot change the state itself.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from mpilot.core.clock import Clock
from mpilot.core.types import FailureCategory, RunId, RunStatus
from mpilot.models.coordination import Lease
from mpilot.models.domain import LLMCall, Run, ToolCall
from mpilot.models.state import Checkpoint, EscalationCause, ResumePoint, leaving_unit
from mpilot.orchestrator.base import (
    AppendRow,
    BudgetManager,
    EventKind,
    RunEvent,
    RunStore,
    SingleRow,
)

#: Checkpoint fields a handler may set. The rest (state, sequence, budget, counters, the reason
#: of an ending) are the driver's.
HANDLER_FIELDS: Final = frozenset(
    {
        "step_id",
        "attempt_n",
        "attempt_id",
        "sticky",
        "routing",
        "failure_history",
        "last_tool_call_id",
        "last_llm_call_id",
        "completed_calls",
        "in_flight",
        "latest_snapshot_ref",
    }
)
#: What belongs to one unit of work and is dropped when the run moves to another.
_UNIT_FIELDS: Final[Mapping[str, Any]] = {
    "step_id": None,
    "attempt_n": None,
    "attempt_id": None,
    "completed_calls": (),
    "in_flight": None,
}

#: Events that are not a handler's to report: it raises instead (`BudgetExceededError`,
#: `UsageLimitError`, `InputError`, any other error), or the driver decides (approvals, resumes).
DRIVER_EVENTS: Final = frozenset(
    {
        RunEvent.APPROVAL_REQUESTED,
        RunEvent.PLAN_APPROVED,
        RunEvent.PLAN_REJECTED,
        RunEvent.USAGE_LIMIT,
        RunEvent.RESUMED,
        RunEvent.BUDGET_EXCEEDED,
        RunEvent.FAILED,
        RunEvent.CANCELLED,
    }
)
_NEEDS_REASON: Final = frozenset({RunEvent.ESCALATE, RunEvent.BASELINE_RED})


@dataclass(frozen=True)
class StepResult:
    """What happened in a state. `changes` (`HANDLER_FIELDS` only) and `rows` go into the
    checkpoint that makes the state change, in its transaction."""

    event: RunEvent
    reason: str | None = None  # why the run is given up, or its baseline is red
    category: FailureCategory | None = None  # set exactly with ESCALATE (FR-17)
    changes: Mapping[str, Any] = field(default_factory=dict)
    rows: Sequence[AppendRow] = ()

    def __post_init__(self) -> None:
        if (self.category is not None) != (self.event is RunEvent.ESCALATE):
            raise ValueError("a category goes with ESCALATE, and only with it")
        if self.event in _NEEDS_REASON and not self.reason:
            raise ValueError(f"{self.event} needs a reason")

    @property
    def cause(self) -> EscalationCause | None:
        """For the checkpoint that enters ESCALATED."""
        if self.category is None or self.reason is None:
            return None
        return EscalationCause(category=self.category, reason=self.reason)


class Workbench(Protocol):
    """A run's live resources (sandbox, workspace, mirror) for as long as one process drives it.
    Opening one is cheap and touches nothing; its handlers create what they need in it.

    `reap` and `close` have a time limit. Once cancelled they must remove nothing more, not even
    from a thread that is still running: the driver gives up the lease next, and what is there
    then may be another process's."""

    async def reap(self) -> None:
        """Remove whatever any process left running for this run (`SandboxDriver.reap`), and
        verify it is gone. Called before anything else touches the workspace, and again if
        `close` fails."""
        ...

    async def restore(self, cp: Checkpoint) -> None:
        """Bring the workspace back to `cp`: the export after a pause (checked against
        `cp.export_digest`), else the latest host snapshot, else the base commit (§10.1).
        Before a base commit is known there is nothing to bring back."""
        ...

    async def export(self) -> tuple[str, str]:
        """Copy the workspace out before a pause: its directory and digest (FR-21)."""
        ...

    async def close(self) -> None:
        """Remove what this process created. Idempotent."""
        ...


class RunContext[B: Workbench]:
    """One run, as the process driving it sees it. Every write carries the lease."""

    def __init__(
        self,
        *,
        store: RunStore,
        lease: Lease,
        clock: Clock,
        budget: BudgetManager,
        bench: B,
        last: Checkpoint,
    ) -> None:
        self.store = store
        self.lease = lease
        self.clock = clock
        self.budget = budget
        self.bench = bench
        #: The latest checkpoint.
        self.last = last
        #: Set for the first handler after a resume: the calls it must not repeat, and the one
        #: to restart (FR-21).
        self.resumed: ResumePoint | None = None

    @property
    def run_id(self) -> RunId:
        return self.lease.run_id

    @property
    def run(self) -> Run:
        return self.store.get_run(self.run_id)

    @property
    def state(self) -> RunStatus:
        return self.last.status

    def save_run(self, **changes: Any) -> Run:
        """Fill in what was learned about the run (`base_sha`, `spec`, `env`, `branch`)."""
        run = Run.model_validate({**self.run.model_dump(), **changes})
        self.store.save_run(run, lease=self.lease)
        return run

    def put(self, row: SingleRow) -> None:
        self.store.put(row, lease=self.lease)

    def append(self, row: AppendRow) -> None:
        self.store.append(row, lease=self.lease)

    def publish(self, kind: EventKind, data: dict[str, Any]) -> None:
        self.store.append_event(self.run_id, kind, data, lease=self.lease)

    def checkpoint(self, *, rows: Sequence[AppendRow] = (), **changes: Any) -> Checkpoint:
        """Record progress within the state (after every tool call and role call, NFR-4)."""
        return self.write(self.state, rows=rows, changes=handler_changes(changes))

    def write(
        self, status: RunStatus, *, rows: Sequence[AppendRow] = (), changes: Mapping[str, Any]
    ) -> Checkpoint:
        """The driver's: the next checkpoint, in state `status`. What belonged to a unit of
        work (`Checkpoint.unit_key`) that is over is dropped, unless `changes` sets it, and its
        rows that no checkpoint counted yet are counted now."""
        last = self.last
        was = last.paused_at_state or last.status
        paused_at = was if status is RunStatus.PAUSED_LIMIT else None
        reset: dict[str, Any] = {}
        if (paused_at or status) is not was:
            reset = dict(_UNIT_FIELDS)
        elif changes.get("step_id", last.step_id) != last.step_id:
            reset = dict(_UNIT_FIELDS)  # an attempt belongs to its step
        elif changes.get("attempt_n", last.attempt_n) != last.attempt_n:
            reset = {"completed_calls": (), "in_flight": None}
        if reset and not status.is_terminal:  # nothing resumes an ended run
            changes = {**changes, **self._left_over(rows, changes)}
        cp = Checkpoint.model_validate(
            {
                **last.model_dump(),
                "export_dir": None,
                "export_digest": None,
                **reset,
                **changes,
                "seq": last.seq + 1,
                "at": self.clock.now(),
                "status": status,
                "paused_at_state": paused_at,
                "budget": self.budget.state().model_dump(),
            }
        )
        self.record(cp, rows=rows)
        return cp

    def _left_over(self, rows: Sequence[AppendRow], changes: Mapping[str, Any]) -> dict[str, Any]:
        """Rows of the unit that ends, stored or in `rows`, after the marks in `changes`."""
        counted = {
            k: changes[k]
            for k in ("routing", "last_llm_call_id", "last_tool_call_id")
            if k in changes
        }
        before = Checkpoint.model_validate({**self.last.model_dump(), **counted})
        calls = [*self.store.rows(self.run_id, LLMCall)]
        tool_calls = [*self.store.rows(self.run_id, ToolCall)]
        return leaving_unit(
            before,
            calls + [r for r in rows if isinstance(r, LLMCall)],
            tool_calls + [r for r in rows if isinstance(r, ToolCall)],
        )

    def record(self, cp: Checkpoint, *, rows: Sequence[AppendRow] = ()) -> None:
        self.store.checkpoint(cp, lease=self.lease, rows=rows)
        self.last = cp


def handler_changes(changes: Mapping[str, Any]) -> Mapping[str, Any]:
    foreign = sorted(set(changes) - HANDLER_FIELDS)
    if foreign:
        raise ValueError(f"not a handler's to set: {', '.join(foreign)}")
    return changes


#: One state's work. Raise `InputError` for something the user has to fix (END_ERROR, exit 2),
#: `BudgetExceededError`, `AttemptCapError` or `UsageLimitError` for those; any other exception
#: ends the run END_ERROR. It is cancelled (`asyncio.CancelledError`) when the run is. An
#: exception group whose errors are all of one kind (an `asyncio.TaskGroup`) counts as that kind.
type Handler[B: Workbench] = Callable[[RunContext[B]], Awaitable[StepResult]]
