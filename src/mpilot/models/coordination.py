"""Process coordination: one driver per run, and requests other processes make (P1-12c,
SPEC §10.1, §13.1, FR-21, NFR-4, C6).

- **Driver lease.** Only the process holding a run's lease may write the run's state
  (`save_run`, rows, checkpoints). A lease expires unless renewed (a crashed driver frees the
  run), and every takeover raises its fencing `token`. Writes carry the lease and the store
  refuses any whose token is not the current one, so a stalled driver that lost its lease can
  never write again, not even after the new holder has finished.
- **Requests.** `mpilot cancel` and `mpilot approve` run in other processes. They record a
  request in the run's `RunControl` (durable, no lease needed). A live driver meets a cancel
  at its next checkpoint (the store refuses anything but END_CANCELLED from then on) and
  polls for a plan decision while it waits in AWAITING_APPROVAL. With no live driver, the
  requesting process takes the lease and applies the request itself.
- **CP-1.** A plan decision names the plan it is about by its content (`Plan.digest`). The
  plan cannot change from the moment the run waits for the decision, so what the human reads
  is what the decision covers, and neither can what the plan is for (`PLAN_BASIS`: the
  migration target, the repository, the base commit). A run created with `approval_required`
  never reaches a state that carries out the plan without a recorded approval of the stored
  plan (P3-05a).

The rules are pure functions here, so the SQLite store and the in-memory double apply exactly
the same ones.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from mpilot.core.errors import LeaseHeldError, LeaseLostError
from mpilot.core.types import RunId, RunStatus
from mpilot.models.domain import Plan, PositiveInt, Run
from mpilot.models.state import Checkpoint


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PlanDecision(StrEnum):
    """The human's answer at CP-1 (`mpilot approve [--reject]`, §11.5)."""

    APPROVE = "approve"
    REJECT = "reject"


class Lease(_Frozen):
    """The right to drive one run. `token` is the fencing token: it rises with every new
    holder, so writes made under an older lease are refused."""

    run_id: RunId
    holder: str = Field(min_length=1)  # who drives, for `mpilot status` ("mpilot run, pid 42")
    token: PositiveInt
    acquired_at: AwareDatetime
    expires_at: AwareDatetime
    released_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.expires_at <= self.acquired_at:
            raise ValueError("a lease must expire after it was acquired")
        return self

    def live(self, now: datetime) -> bool:
        """Held: not released and not expired. Only a live lease keeps others out."""
        return self.released_at is None and now < self.expires_at


class RunControl(_Frozen):
    """Requests other processes have recorded for a run. Each is made once and never undone."""

    run_id: RunId
    cancel_requested_at: AwareDatetime | None = None
    cancel_reason: str | None = None
    plan_decision: PlanDecision | None = None
    plan_reason: str | None = None
    plan_decided_at: AwareDatetime | None = None
    #: `Plan.digest` of the plan that was decided on.
    plan_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.cancel_reason is not None and self.cancel_requested_at is None:
            raise ValueError("cancel_reason needs a cancel request")
        if (
            len({v is None for v in (self.plan_decision, self.plan_decided_at, self.plan_digest)})
            > 1
        ):
            raise ValueError("plan_decision, plan_decided_at and plan_digest are set together")
        if self.plan_reason is not None and self.plan_decision is None:
            raise ValueError("plan_reason needs a plan decision")
        return self

    @property
    def cancel_requested(self) -> bool:
        return self.cancel_requested_at is not None


def take_lease(
    current: Lease | None, run_id: RunId, holder: str, *, now: datetime, ttl_s: float
) -> Lease:
    """The lease `holder` gets, given the run's current one: a new lease with the next token.
    Any live lease raises `LeaseHeldError`, whoever holds it: holder names are labels, not
    identities, so the same name asking twice is two drivers (extend a lease with `renew`)."""
    if ttl_s <= 0:
        raise ValueError("ttl_s must be positive")
    expires = now + timedelta(seconds=ttl_s)
    if current is not None and current.live(now):
        raise LeaseHeldError(
            f"run {run_id} is being driven by {current.holder} (lease until "
            f"{current.expires_at.isoformat()})"
        )
    token = current.token + 1 if current is not None else 1
    return Lease(run_id=run_id, holder=holder, token=token, acquired_at=now, expires_at=expires)


def check_fence(current: Lease | None, lease: Lease, run_id: RunId) -> Lease:
    """The run's current lease, if it is `lease` and not released; else `LeaseLostError`. Expiry
    alone does not refuse a write: until someone else takes over, nobody else can write
    either, and the takeover raises the token."""
    if lease.run_id != run_id:
        raise LeaseLostError(f"a lease for {lease.run_id} cannot write to {run_id}")
    if current is None or (current.token, current.holder) != (lease.token, lease.holder):
        holder = "nobody" if current is None else f"{current.holder} (token {current.token})"
        raise LeaseLostError(f"lease {lease.token} on {run_id} is no longer current: {holder}")
    if current.released_at is not None:
        raise LeaseLostError(f"lease {lease.token} on {run_id} was released")
    return current


def renew(current: Lease | None, lease: Lease, *, now: datetime, ttl_s: float) -> Lease:
    """`lease` with a new expiry, if it is still current (`check_fence`)."""
    if ttl_s <= 0:
        raise ValueError("ttl_s must be positive")
    held = check_fence(current, lease, lease.run_id)
    return held.model_copy(update={"expires_at": now + timedelta(seconds=ttl_s)})


#: States a run may reach from AWAITING_APPROVAL without a recorded approval (CP-1, §7.4):
#: still waiting (or paused while waiting), the endings §7.4 allows from any state, and the
#: two endings that have their own recorded request.
_WITHOUT_APPROVAL = frozenset(
    {
        RunStatus.AWAITING_APPROVAL,
        RunStatus.END_ERROR,
        RunStatus.END_BUDGET_EXCEEDED,
        RunStatus.END_CANCELLED,
        RunStatus.END_REJECTED,
    }
)


#: The states in which the plan is being, or has been, carried out: BUMPED (the first change to
#: the tree is made) to a success. The bump itself runs in PLANNED (§7.4), where the store cannot
#: see it: the driver has to look for the approval before it starts the bump, not only here.
CARRIES_OUT_THE_PLAN = frozenset(
    {
        RunStatus.BUMPED,
        RunStatus.CODEMODS_APPLIED,
        RunStatus.REPAIR_LOOP,
        RunStatus.INTEGRITY_CHECK,
        RunStatus.REVIEW,
        RunStatus.PR_OPENED,
        RunStatus.END_SUCCESS,
    }
)


def transition_problems(
    new_state: RunStatus,
    previous: RunStatus,
    control: RunControl,
    *,
    approval_required: bool,
    plan_digest: str | None,
) -> list[str]:
    """What a checkpoint moving the run from `previous` to `new_state` needs from the
    recorded requests. Both are effective states: the state a paused run paused in
    (`Checkpoint.unit_key[0]`), so a pause can never stand in for leaving a state. A pending
    cancel is not listed here: the store raises `CancelRequestedError` for it first.
    `approval_required` is the run's, `plan_digest` the stored plan's (None = no plan).

    - END_CANCELLED only after a cancel request (C6): a driver cannot invent one.
    - END_REJECTED only after a recorded reject.
    - From AWAITING_APPROVAL, anything outside `_WITHOUT_APPROVAL` only after a recorded
      approve: CP-1 is a human decision (§11.5), never the driver's.
    - AWAITING_APPROVAL needs a stored plan: there must be something to decide on.
    - With `approval_required`, `CARRIES_OUT_THE_PLAN` only after a recorded approve, whatever
      the previous state: a driver that skips the wait is refused too.
    - Those states never with an approval of another plan than the stored one.
    """
    approved = control.plan_decision is PlanDecision.APPROVE
    problems: list[str] = []
    if new_state is RunStatus.END_CANCELLED and not control.cancel_requested:
        problems.append("END_CANCELLED needs a recorded cancel request")
    if new_state is RunStatus.END_REJECTED and control.plan_decision is not PlanDecision.REJECT:
        problems.append("END_REJECTED needs a recorded plan rejection (CP-1)")
    if (
        previous is RunStatus.AWAITING_APPROVAL
        and new_state not in _WITHOUT_APPROVAL
        and not approved
    ):
        problems.append(f"leaving AWAITING_APPROVAL for {new_state} needs a recorded approval")
    if new_state is RunStatus.AWAITING_APPROVAL and plan_digest is None:
        problems.append("AWAITING_APPROVAL with no plan to approve")
    if new_state in CARRIES_OUT_THE_PLAN:
        if approval_required and not approved:
            problems.append(f"{new_state} needs a recorded approval of the plan (--approve-plan)")
        if approved and control.plan_digest != plan_digest:
            problems.append(f"{new_state}: the stored plan is not the one that was approved")
    return problems


def plan_problem(
    plan: Plan, stored: Plan | None, state: RunStatus, control: RunControl
) -> str | None:
    """Why `plan` may not be stored over `stored` (CP-1), in the effective state `state`:

    - its `approved` must agree with the recorded decision: the driver copies the human's
      answer, it never makes one up
    - from the moment the run waits for a decision its content (`Plan.digest`) is fixed: a
      human reads it, and then their answer covers exactly that. Step progress may change.
    """
    if plan.approved is not None:
        expected = PlanDecision.APPROVE if plan.approved else PlanDecision.REJECT
        if control.plan_decision is not expected:
            return f"Plan.approved={plan.approved} without a recorded {expected} decision (CP-1)"
    fixed = control.plan_digest
    if fixed is None and state is RunStatus.AWAITING_APPROVAL and stored is not None:
        fixed = stored.digest
    if fixed is not None and plan.digest != fixed:
        return "the plan cannot change once a human was asked to approve it (CP-1)"
    return None


def plan_decision_problem(run: Run, control: RunControl, stored: Plan | None) -> str | None:
    """Why a plan decision may not be recorded now: it is made once, only while the run waits
    for it, and about a plan that exists (CP-1)."""
    if (run.paused_at_state or run.status) is not RunStatus.AWAITING_APPROVAL:
        return f"run {run.id} is not awaiting plan approval ({run.status})"
    if control.plan_decision is not None:
        return f"run {run.id}'s plan was already decided: {control.plan_decision}"
    if stored is None:
        return f"run {run.id} has no plan to decide on"
    return None


class Renewal(_Frozen):
    """What `RunStore.renew_lease` returns: the extended lease and the run's requests, so a
    driver's heartbeat sees a cancel even while it is not checkpointing (a long tool call,
    waiting for approval) and cannot forget to look."""

    lease: Lease
    control: RunControl


#: `Run` fields only a checkpoint may change.
CHECKPOINT_OWNED = ("status", "paused_at_state", "spent", "terminal_reason", "input_error")


#: `Run` fields a plan is made for. They are fixed with the plan: from the moment the run waits
#: for a decision. Before that they may still be filled in. `env` is not one of them: it says how
#: to run the repository, and the migration may have to change it (a runtime version, a lockfile).
PLAN_BASIS = ("spec", "repo_url", "base_sha")


def run_change_problem(stored: Run, new: Run, control: RunControl) -> str | None:
    """Why `save_run` may not replace `stored` with `new`."""
    if stored.approval_required != new.approval_required:
        return "approval_required is fixed when the run is created (CP-1)"
    if stored.request != new.request:
        return "the request is fixed when the run is created"
    changed = [f for f in CHECKPOINT_OWNED if getattr(stored, f) != getattr(new, f)]
    if changed:
        return f"{', '.join(changed)} change only through a checkpoint (it is authoritative)"
    waiting = (stored.paused_at_state or stored.status) is RunStatus.AWAITING_APPROVAL
    if waiting or control.plan_decision is not None:
        changed = [f for f in PLAN_BASIS if getattr(stored, f) != getattr(new, f)]
        if changed:
            return f"{', '.join(changed)} cannot change once a human was asked to approve (CP-1)"
    return None


def run_following(run: Run, cp: Checkpoint) -> Run:
    """`run` with the fields the checkpoint owns taken from `cp`: status, paused state, spent,
    terminal reason and input error (the checkpoint is authoritative)."""
    return Run.model_validate(
        {
            **run.model_dump(),
            "status": cp.status,
            "paused_at_state": cp.paused_at_state,
            "spent": cp.budget.spent.model_dump(),
            "terminal_reason": cp.terminal_reason,
            "input_error": cp.input_error,
        }
    )
