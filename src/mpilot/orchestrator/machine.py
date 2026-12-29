"""The state-machine driver (P3-05b; SPEC §7.4, §10.1, NFR-2, NFR-4, FR-21, C6).

One loop: ask the state's handler what happened, look the next state up (`states.py`), write the
checkpoint that makes the change, repeat until the run ends, pauses, or waits for an approval
nobody here waits for. Everything a run needs to go on is in the store, so `drive`, `resume`,
`decide_plan` and `cancel` are the same thing done by whichever process holds the lease: take it,
remove what an earlier process left running, continue from the latest checkpoint.

What ends a run, and what does not:
- A handler's error ends it (`_outcome`): there is a state to record and a reason.
- An error while *taking over* (Docker is not running, a damaged export) does not: nothing was
  tried yet. The lease is released, the error goes to the caller, and the run can be resumed.
- An interrupted driver (Ctrl-C) does not either: it tears down and releases the lease. A killed
  one leaves both to the next process, which waits for the lease to expire.
- The sandbox is torn down *before* the checkpoint that ends or pauses the run, while the lease is
  still held, so no other process can meet it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from mpilot.core.clock import Clock, SystemClock
from mpilot.core.errors import (
    AttemptCapError,
    BudgetExceededError,
    CancelRequestedError,
    InputError,
    LeaseHeldError,
    LeaseLostError,
    MpilotError,
    RunEndedError,
    UsageLimitError,
)
from mpilot.core.types import FailureCategory, RunId, RunStatus, new_run_id
from mpilot.knowledge.base import DetectOverrides
from mpilot.knowledge.goal import GoalFlags, parse_goal
from mpilot.models.coordination import Lease, PlanDecision
from mpilot.models.domain import LLMCall, Plan, Run, RunRequest, ToolCall
from mpilot.models.state import BudgetState, Checkpoint, resume_point
from mpilot.orchestrator.base import (
    BudgetManager,
    EventKind,
    RunEvent,
    RunStore,
    TransitionTable,
)
from mpilot.orchestrator.context import (
    DRIVER_EVENTS,
    Handler,
    RunContext,
    StepResult,
    Workbench,
    handler_changes,
)
from mpilot.orchestrator.states import RunTransitions
from mpilot.orchestrator.watch import GRACE_S, POLL_S, LeaseWatch
from mpilot.vcs.intake import parse_repo

logger = logging.getLogger(__name__)

_MAX_REASON_CHARS: Final = 2000
#: How long removing a sandbox may take before the run goes on (or ends) without it. A Docker
#: daemon that hangs would otherwise block the run, and everyone who asked to cancel it.
TEARDOWN_S: Final = 120.0
_CANCELLED: Final = StepResult(RunEvent.CANCELLED)  # why is in the request
#: No time cap here (§7.4): the work is done, or given up, and only the record of it is left. An
#: open PR would otherwise end END_BUDGET_EXCEEDED, and an escalation would lose its report. Nor
#: while a human decides (NFR-2).
UNTIMED: Final = frozenset({RunStatus.PR_OPENED, RunStatus.ESCALATED, RunStatus.AWAITING_APPROVAL})


def goal_flags(req: RunRequest) -> GoalFlags:
    return GoalFlags(
        package=req.package,
        from_version=req.from_version,
        to=req.to_version,
        replace="=".join(req.replace) if req.replace else None,
    )


def check_request(req: RunRequest) -> RunRequest:
    """What can be said about a request before a run exists. `InputError` (exit 2) for a
    repository, goal or test command nobody can read. A local folder becomes an absolute path:
    another process, started elsewhere, may resume the run."""
    source = parse_repo(req.repo)
    if isinstance(source, Path):
        folder = Path(os.path.abspath(source.expanduser()))
        if not folder.is_dir():
            raise InputError(f"{req.repo} is not a folder")
        req = req.model_copy(update={"repo": str(folder)})
    if req.goal or req.package or req.replace:  # else a bot PR says what to do (FR-19)
        parse_goal(req.goal or "", goal_flags(req))
    try:
        DetectOverrides(test_cmd=req.test_cmd)
    except ValidationError as exc:
        raise InputError(f"--test-cmd: {exc.errors()[0]['msg']}") from exc
    return req


class _Drive[B: Workbench]:
    """One process driving one run, from taking the lease to giving it up."""

    def __init__(self, ctx: RunContext[B], watch: LeaseWatch, teardown_s: float) -> None:
        self.ctx = ctx
        self.watch = watch
        self.teardown_s = teardown_s
        #: The workspace is not this checkpoint's yet: restore it before a handler runs.
        self.stale: Checkpoint | None = None
        self._closed = False
        self._left_behind: str | None = None

    async def teardown(self) -> str | None:
        """Remove the sandbox, once (again if that was interrupted). What is wrong, if it may
        still be there."""
        if not self._closed:
            self._left_behind = await self._remove()
            self._closed = True
        return self._left_behind

    async def _remove(self) -> str | None:
        try:
            await self._bounded(self.ctx.bench.close(), "closing the sandbox")
            return None
        except Exception:
            logger.exception("closing the sandbox of %s failed", self.ctx.run_id)
        try:
            # Not once the run is another process's: what is there now may be its.
            if self.watch.still_ours():
                await self.reap()
            return None
        except Exception as exc:
            logger.exception("removing the sandbox of %s failed", self.ctx.run_id)
            return f"its sandbox may still be running: {exc}"

    async def reap(self) -> None:
        await self._bounded(self.ctx.bench.reap(), "removing earlier containers")

    async def _bounded(self, work: Coroutine[Any, Any, None], what: str) -> None:
        """Not `asyncio.timeout`: that waits for as long as the work ignores being stopped."""
        task = asyncio.create_task(work)
        try:
            await asyncio.wait({task}, timeout=self.teardown_s)
            if not task.done():
                raise TimeoutError(f"{what} took over {self.teardown_s:g} s")
            if task.cancelled():
                raise RuntimeError(f"{what} cancelled itself")
            task.result()
        finally:
            if not task.done():
                task.cancel()
                await self.watch.ended(task)


class RunDriver[B: Workbench]:
    """`Orchestrator`. `handlers` has one entry per state whose work this version can do; a run
    that reaches another state ends END_ERROR and says so."""

    def __init__(
        self,
        store: RunStore,
        handlers: Mapping[RunStatus, Handler[B]],
        *,
        open_bench: Callable[[Run], B],
        budget_for: Callable[[Run, BudgetState], BudgetManager],
        config_hash: str,
        preflight: Callable[[], None] | None = None,
        table: TransitionTable | None = None,
        clock: Clock | None = None,
        lease_ttl_s: float = 60.0,
        poll_s: float = POLL_S,
        grace_s: float = GRACE_S,
        teardown_s: float = TEARDOWN_S,
        wait_for_approval: bool = True,
        holder: str | None = None,
    ) -> None:
        self._store = store
        self._handlers = dict(handlers)
        self._open_bench = open_bench
        self._budget_for = budget_for
        self._config_hash = config_hash
        self._preflight = preflight  # raises if this host cannot run anything (§9.5)
        self._table = table or RunTransitions()
        self._clock = clock or SystemClock()
        self._ttl_s = lease_ttl_s
        self._poll_s = poll_s
        self._grace_s = grace_s
        self._teardown_s = teardown_s
        self._wait_for_approval = wait_for_approval
        self._holder = holder or f"mpilot (pid {os.getpid()})"

    # -- the Orchestrator methods

    async def start(self, req: RunRequest) -> RunId:
        req = check_request(req)
        if self._preflight is not None:
            self._preflight()
        run = Run(
            id=new_run_id(),
            created_at=self._clock.now(),
            status=RunStatus.INIT,
            repo_url=req.repo,
            budgets=req.budgets,
            config_hash=self._config_hash,
            approval_required=req.approve_plan,
            request=req,
        )
        self._store.create_run(run)
        return run.id

    async def drive(self, run_id: RunId) -> RunStatus:
        return await self._drive(self._acquire(run_id))

    async def resume(self, run_id: RunId) -> RunStatus:
        return await self.drive(run_id)

    async def decide_plan(self, run_id: RunId, *, approve: bool, reason: str | None) -> None:
        asked = PlanDecision.APPROVE if approve else PlanDecision.REJECT
        recorded = self._store.control(run_id).plan_decision
        if recorded is not asked:  # the same answer again: applying it failed before
            self._store.request_plan_decision(run_id, approve=approve, reason=reason)

        def applied() -> bool:
            run = self._store.get_run(run_id)
            return (run.paused_at_state or run.status) is not RunStatus.AWAITING_APPROVAL

        await self._apply_request(run_id, applied)

    async def cancel(self, run_id: RunId) -> None:
        self._store.request_cancel(run_id)
        await self._apply_request(run_id, lambda: self._store.get_run(run_id).status.is_terminal)

    def _acquire(self, run_id: RunId) -> Lease:
        return self._store.acquire_lease(run_id, self._holder, ttl_s=self._ttl_s)

    async def _apply_request(self, run_id: RunId, applied: Callable[[], bool]) -> None:
        """Wait until the live driver has applied a recorded request; if there is none, or it
        died and its lease runs out, drive the run from here."""
        while not applied():
            try:
                lease = self._acquire(run_id)
            except LeaseHeldError:
                await asyncio.sleep(self._poll_s)
            except RunEndedError:
                return
            else:
                await self._drive(lease)
                return

    # -- one process driving one run

    async def _drive(self, lease: Lease) -> RunStatus:
        try:
            run = self._store.get_run(lease.run_id)
            last = self._store.latest_checkpoint(run.id)
            bench = self._open_bench(run)
            budget = self._budget_for(run, last.budget if last else BudgetState())
            watch = LeaseWatch(
                self._store,
                lease,
                clock=self._clock,
                ttl_s=self._ttl_s,
                poll_s=self._poll_s,
                grace_s=self._grace_s,
            )
            async with watch:
                ctx = RunContext(
                    store=self._store,
                    lease=lease,
                    clock=self._clock,
                    budget=budget,
                    bench=bench,
                    last=last or self._first(run),
                )
                drive = _Drive(ctx, watch, self._teardown_s)
                try:
                    await drive.reap()  # an earlier process's containers still mount the workspace
                    with contextlib.suppress(CancelRequestedError):  # the loop applies it
                        self._take_over(drive, fresh=last is None)
                    return await self._loop(drive)
                except LeaseLostError as exc:
                    watch.lost = exc
                    raise
                finally:
                    await drive.teardown()
        finally:
            self._store.release_lease(lease)  # a no-op once the run ended or was taken over

    def _first(self, run: Run) -> Checkpoint:
        return Checkpoint(run_id=run.id, seq=0, at=self._clock.now(), status=run.status)

    def _take_over(self, drive: _Drive[B], *, fresh: bool) -> None:
        """Write what a resume writes first (`resume_point`, §10.1). Not for a cancelled run:
        a cancel must work even where the rows and the checkpoint disagree."""
        ctx = drive.ctx
        if self._store.control(ctx.run_id).cancel_requested:
            return
        if fresh:
            ctx.record(ctx.last)
            return
        point = resume_point(
            ctx.last,
            self._store.rows(ctx.run_id, LLMCall),
            self._store.rows(ctx.run_id, ToolCall),
            at=self._clock.now(),
        )
        for cp in point.checkpoints:
            ctx.record(cp)
        ctx.resumed = point
        drive.stale = ctx.last

    async def _loop(self, drive: _Drive[B]) -> RunStatus:
        ctx = drive.ctx
        while True:
            step = self._before_work(ctx)
            if step is None and ctx.state is RunStatus.AWAITING_APPROVAL:
                if not self._wait_for_approval and self._decision(ctx) is None:
                    return ctx.state
                step = await self._outcome(drive, lambda: self._approval(ctx))
            if step is None and drive.stale is not None:
                step = await self._restore(drive, drive.stale)
            if step is None:
                step = await self._outcome(drive, lambda: self._handle(ctx))
                ctx.resumed = None
            status = await self._apply(drive, step)
            if status.is_terminal or status is RunStatus.PAUSED_LIMIT:
                return status

    def _before_work(self, ctx: RunContext[B]) -> StepResult | None:
        """What the driver decides itself, before a handler may start."""
        control = self._store.control(ctx.run_id)
        if control.cancel_requested:
            return _CANCELLED
        approved = control.plan_decision is PlanDecision.APPROVE
        if ctx.state is RunStatus.PLANNED and ctx.run.approval_required and not approved:
            # The bump runs in PLANNED, where the store cannot refuse it (CP-1).
            return StepResult(RunEvent.APPROVAL_REQUESTED)
        return None

    async def _restore(self, drive: _Drive[B], cp: Checkpoint) -> StepResult | None:
        """Bring the workspace back; after a pause, that is what leaving it needs. An error here
        is the caller's: the run stays as it was and can be resumed."""
        try:
            await drive.watch.run(lambda: drive.ctx.bench.restore(cp))
        except CancelRequestedError:
            return _CANCELLED
        drive.stale = None
        return StepResult(RunEvent.RESUMED) if cp.status is RunStatus.PAUSED_LIMIT else None

    async def _handle(self, ctx: RunContext[B]) -> StepResult:
        handler = self._handlers.get(ctx.state)
        if handler is None:
            raise MpilotError(f"this version cannot continue a run from {ctx.state}")
        step = await handler(ctx)
        if step.event in DRIVER_EVENTS:
            raise MpilotError(f"the handler of {ctx.state} may not report {step.event}")
        handler_changes(step.changes)
        return step

    def _decision(self, ctx: RunContext[B]) -> PlanDecision | None:
        return self._store.control(ctx.run_id).plan_decision

    def _decision_so_far(self, ctx: RunContext[B]) -> PlanDecision | None:
        """A busy database is no reason to end a run that only waits."""
        try:
            return self._decision(ctx)
        except Exception:
            logger.warning("could not read the plan decision of %s", ctx.run_id, exc_info=True)
            return None

    async def _approval(self, ctx: RunContext[B]) -> StepResult:
        """Wait for the human (CP-1). Their time is not the run's (NFR-2)."""
        ctx.budget.pause()
        try:
            while (decision := self._decision_so_far(ctx)) is None:
                await asyncio.sleep(self._poll_s)
        finally:
            ctx.budget.resume()
        approved = decision is PlanDecision.APPROVE
        [plan] = self._store.rows(ctx.run_id, Plan)
        ctx.put(plan.model_copy(update={"approved": approved}))
        if approved:
            return StepResult(RunEvent.PLAN_APPROVED)
        reason = self._store.control(ctx.run_id).plan_reason
        return StepResult(RunEvent.PLAN_REJECTED, reason or "the plan was rejected")

    async def _outcome(self, drive: _Drive[B], work: Callable[[], Any]) -> StepResult:
        """The step `work` reports, or the one its error stands for. Losing the lease has none:
        the run is another process's."""
        timed = drive.ctx.state not in UNTIMED
        try:
            step: StepResult = await drive.watch.run(
                work, check=drive.ctx.budget.check_time if timed else None
            )
            return step
        except LeaseLostError:
            raise
        except Exception as exc:
            return self._for_error(exc)

    @staticmethod
    def _for_error(exc: Exception) -> StepResult:
        while isinstance(exc, ExceptionGroup) and len({type(e) for e in exc.exceptions}) == 1:
            exc = exc.exceptions[0]  # parallel calls that failed for the same reason
        match exc:
            case CancelRequestedError():
                return _CANCELLED
            case UsageLimitError():
                return StepResult(RunEvent.USAGE_LIMIT, str(exc))
            case BudgetExceededError():
                return StepResult(RunEvent.BUDGET_EXCEEDED, str(exc))
            case AttemptCapError():
                return StepResult(
                    RunEvent.ESCALATE, str(exc) or "attempts", FailureCategory.BUDGET_EXHAUSTED
                )
            case InputError():
                return StepResult(RunEvent.FAILED, str(exc), changes={"input_error": True})
        logger.error("the run failed", exc_info=exc)
        return StepResult(RunEvent.FAILED, f"{type(exc).__name__}: {exc}")

    async def _apply(self, drive: _Drive[B], step: StepResult) -> RunStatus:
        """Make the state change. If the store or the table refuses it, the run ends for that
        reason instead; if it refuses even that, the error is the caller's."""
        try:
            return await self._change(drive, step)
        except (LeaseLostError, asyncio.CancelledError):
            raise
        except CancelRequestedError:
            # The work was done all the same: its rows are kept.
            return await self._change(drive, replace(_CANCELLED, rows=step.rows))
        except Exception as exc:
            if step.event in (RunEvent.FAILED, RunEvent.CANCELLED, RunEvent.USAGE_LIMIT):
                raise
            failed = self._for_error(exc)
            if step.reason:  # what the handler had to say is still worth reading
                why = f"{failed.reason}; after {step.event}: {step.reason}"
                failed = replace(failed, reason=why)
            return await self._apply(drive, failed)

    async def _change(self, drive: _Drive[B], step: StepResult) -> RunStatus:
        ctx = drive.ctx
        step, changes = self._counted(ctx.last, step)
        resuming = step.event is RunEvent.RESUMED
        after = self._table.next_state(
            ctx.state, step.event, paused_at=ctx.last.paused_at_state if resuming else None
        )
        if after is RunStatus.PAUSED_LIMIT:
            directory, digest = await ctx.bench.export()
            changes |= {"export_dir": directory, "export_digest": digest}
        if after is RunStatus.ESCALATED and not resuming:  # a pause kept the cause
            changes["escalation"] = step.cause
        if after.is_terminal or after is RunStatus.PAUSED_LIMIT:
            left_behind = await drive.teardown()
            if after.is_terminal:
                said = "; ".join(t for t in (self._reason(ctx, step), left_behind) if t)
                changes["terminal_reason"] = said[:_MAX_REASON_CHARS] or None
        ctx.write(after, rows=step.rows, changes=changes)
        if step.event is RunEvent.APPROVAL_REQUESTED:
            self._announce(ctx)
        return after

    def _announce(self, ctx: RunContext[B]) -> None:
        """Tell whoever follows the log. The state is what counts (AWAITING_APPROVAL, with its
        own event): a crash or a busy database here loses only this."""
        try:
            [plan] = self._store.rows(ctx.run_id, Plan)
            ctx.publish(
                EventKind.APPROVAL_REQUESTED, {"plan_id": plan.id, "plan_digest": plan.digest}
            )
        except LeaseLostError:
            raise
        except Exception:
            logger.warning("could not announce the plan of %s", ctx.run_id, exc_info=True)

    def _reason(self, ctx: RunContext[B], step: StepResult) -> str | None:
        """Why the run ended."""
        if step.event is RunEvent.CANCELLED:
            return self._store.control(ctx.run_id).cancel_reason or "cancelled"
        if step.event is RunEvent.REPORT_WRITTEN and (cause := ctx.last.escalation):
            return f"{cause.category}: {cause.reason}"
        return step.reason

    @staticmethod
    def _counted(last: Checkpoint, step: StepResult) -> tuple[StepResult, dict[str, Any]]:
        """§7.4's "once": a second gate failure and a second revise give the run up."""
        changes = dict(step.changes)
        if step.event is RunEvent.INTEGRITY_FAILED:
            changes["integrity_failures"] = last.integrity_failures + 1
            if last.integrity_failures:
                why = step.reason or "the integrity gate failed again"
                step = replace(
                    step,
                    event=RunEvent.ESCALATE,
                    category=FailureCategory.INTEGRITY_BLOCKED,
                    reason=why,
                )
        elif step.event is RunEvent.CRITIC_REVISE:
            if last.critic_revisions:
                why = step.reason or "the Critic asked for a second revision"
                step = replace(
                    step,
                    event=RunEvent.ESCALATE,
                    category=FailureCategory.CRITIC_REJECTED,
                    reason=why,
                )
            else:
                changes["critic_revisions"] = 1
        return step, changes
