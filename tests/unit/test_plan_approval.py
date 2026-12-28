"""P3-05a: a plan approval covers one plan's content, and a run that asked for one cannot go
past PLANNED without it (CP-1, SPEC §7.4, §10.1, §11.5). Against both stores."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_coordination import RUN, T0, TTL, state
from test_store import run, sample

from mpilot.core.clock import FakeClock
from mpilot.core.errors import StoreError
from mpilot.core.types import RunStatus as S
from mpilot.models import domain as d
from mpilot.models.coordination import (
    CARRIES_OUT_THE_PLAN,
    Lease,
    PlanDecision,
    RunControl,
    transition_problems,
)
from mpilot.models.store import SqliteRunStore
from mpilot.orchestrator.base import RunStore
from mpilot.testing.infra_doubles import MemoryStore

DIGEST = "a" * 64


def plan(**over: Any) -> d.Plan:
    return sample(d.Plan, **{"run_id": RUN, "approved": None, **over})


def edited(p: d.Plan, **over: Any) -> d.Plan:
    """`p` with its first step changed."""
    return p.model_copy(update={"steps": [p.steps[0].model_copy(update=over), *p.steps[1:]]})


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[RunStore]:
    clock = FakeClock(T0)
    if request.param == "memory":
        yield MemoryStore(clock=clock)
        return
    real = SqliteRunStore.open(tmp_path / "mpilot.db", clock)
    yield real
    real.close()


def planned(store: RunStore, *, approval_required: bool = True, stored: bool = True) -> Lease:
    store.create_run(run(status=S.PLANNED, approval_required=approval_required))
    held = store.acquire_lease(RUN, "mpilot run", ttl_s=TTL)
    if stored:
        store.put(plan(), lease=held)
    return held


def awaiting(store: RunStore) -> Lease:
    held = planned(store)
    store.checkpoint(state(1, S.AWAITING_APPROVAL), lease=held)
    return held


# ---------------------------------------------------------------- the digest


def test_the_digest_covers_everything_a_human_approves() -> None:
    p = plan()
    changes = [
        edited(p, description="something else"),
        edited(p, target_files=["other.ts"]),
        edited(p, flag_justifications={"--force": "it is easier"}),
        p.model_copy(update={"steps": [*p.steps, p.steps[0].model_copy(update={"id": "s-new"})]}),
        p.model_copy(update={"steps": []}),
        p.model_copy(update={"risks": ["new risk"]}),
        p.model_copy(update={"changelog_refs": ["elsewhere"]}),
        p.model_copy(update={"id": "plan-other"}),
    ]
    digests = {p.digest, *(c.digest for c in changes)}
    assert len(digests) == len(changes) + 1


def test_the_digest_ignores_the_answer_and_the_progress() -> None:
    p = plan()
    assert p.model_copy(update={"approved": True}).digest == p.digest
    assert edited(p, status=d.StepStatus.DONE, attempts=5).digest == p.digest


def test_the_digest_only_changes_on_purpose() -> None:
    """A new field in `Plan` or `Step`, even with a default, changes every digest, and then a
    run approved before the upgrade can never reach BUMPED. If this fails, decide that."""
    assert plan().digest == "e9a659af2dfb7c00c3c4ca169857b2c3b06225eae0184509eecab59b4354469f"


def test_the_digest_survives_a_round_trip() -> None:
    p = plan()
    assert d.Plan.model_validate_json(p.model_dump_json()).digest == p.digest


# ---------------------------------------------------------------- pure rules


def test_a_decision_names_its_plan() -> None:
    with pytest.raises(ValidationError, match="set together"):
        RunControl(run_id=RUN, plan_decision=PlanDecision.APPROVE, plan_decided_at=T0)
    with pytest.raises(ValidationError, match="set together"):
        RunControl(run_id=RUN, plan_digest=DIGEST)
    with pytest.raises(ValidationError):
        RunControl(
            run_id=RUN, plan_decision=PlanDecision.APPROVE, plan_decided_at=T0, plan_digest="p-1"
        )


def test_the_states_that_carry_out_the_plan() -> None:
    before = {
        S.INIT,
        S.CLONED,
        S.ENV_DETECTED,
        S.BASELINE_OK,
        S.ANALYZED,
        S.PLANNED,
        S.AWAITING_APPROVAL,
        S.PAUSED_LIMIT,  # never an effective state
        S.ESCALATED,
    }
    endings = {s for s in S if s.is_terminal and s is not S.END_SUCCESS}
    assert set(S) - before - endings == CARRIES_OUT_THE_PLAN


@pytest.mark.parametrize("new", sorted(CARRIES_OUT_THE_PLAN))
@pytest.mark.parametrize("was", [S.INIT, S.PLANNED, S.BUMPED, S.REVIEW])
def test_a_required_approval_is_needed_from_any_state(new: S, was: S) -> None:
    def ok(decision: PlanDecision | None, *, stored: str | None = DIGEST) -> bool:
        control = RunControl(
            run_id=RUN,
            plan_decision=decision,
            plan_decided_at=T0 if decision else None,
            plan_digest=DIGEST if decision else None,
        )
        return not transition_problems(
            new, was, control, approval_required=True, plan_digest=stored
        )

    assert not ok(None)
    assert not ok(PlanDecision.REJECT)
    assert ok(PlanDecision.APPROVE)
    assert not ok(PlanDecision.APPROVE, stored="b" * 64)
    assert not ok(PlanDecision.APPROVE, stored=None)


def test_a_run_that_did_not_ask_needs_no_approval() -> None:
    none = RunControl(run_id=RUN)
    assert not transition_problems(
        S.BUMPED, S.PLANNED, none, approval_required=False, plan_digest=None
    )


# ---------------------------------------------------------------- the stores


def test_planned_cannot_go_on_without_the_approval_it_asked_for(store: RunStore) -> None:
    held = planned(store)
    for refused in (
        state(1, S.BUMPED),
        state(1, S.END_SUCCESS),
        state(1, S.PAUSED_LIMIT, paused_at_state=S.BUMPED),
    ):
        with pytest.raises(StoreError, match="needs a recorded approval"):
            store.checkpoint(refused, lease=held)
    store.checkpoint(state(1, S.ESCALATED), lease=held)  # giving up needs nobody's approval


def test_an_approved_plan_returns_to_planned_and_goes_on(store: RunStore) -> None:
    held = awaiting(store)
    control = store.request_plan_decision(RUN, approve=True)
    assert control.plan_digest == plan().digest
    store.put(plan(approved=True), lease=held)
    store.checkpoint(state(2, S.PLANNED), lease=held)
    store.checkpoint(state(3, S.BUMPED), lease=held)
    assert store.get_run(RUN).status is S.BUMPED


def test_the_plan_is_frozen_while_a_human_reads_it(store: RunStore) -> None:
    held = awaiting(store)
    with pytest.raises(StoreError, match="cannot change"):
        store.put(edited(plan(), description="sneaked in"), lease=held)
    store.checkpoint(
        state(2, S.PAUSED_LIMIT, paused_at_state=S.AWAITING_APPROVAL), lease=held
    )  # a pause is still waiting
    with pytest.raises(StoreError, match="cannot change"):
        store.put(edited(plan(), description="sneaked in"), lease=held)
    assert store.rows(RUN, d.Plan) == [plan()]


@pytest.mark.parametrize("approve", [True, False])
def test_a_decided_plan_never_changes_again(store: RunStore, approve: bool) -> None:
    held = awaiting(store)
    store.request_plan_decision(RUN, approve=approve)
    if approve:
        store.checkpoint(state(2, S.PLANNED), lease=held)
    with pytest.raises(StoreError, match="cannot change"):
        store.put(
            edited(plan(approved=approve), flag_justifications={"--force": "easier"}), lease=held
        )
    progressed = edited(plan(approved=approve), status=d.StepStatus.RUNNING, attempts=1)
    store.put(progressed, lease=held)  # progress is not a change of plan
    assert store.rows(RUN, d.Plan) == [progressed]


def retargeted(r: d.Run) -> list[d.Run]:
    """`r` with what the plan is for changed: the target version, the repository, the commit."""
    package = r.spec.packages[0].model_copy(update={"to_version": "99.0.0"})
    spec = r.spec.model_copy(update={"packages": [package, *r.spec.packages[1:]]})
    return [
        r.model_copy(update={"spec": spec}),
        r.model_copy(update={"repo_url": "https://github.com/example/other"}),
        r.model_copy(update={"base_sha": "f" * 40}),
    ]


def test_what_the_plan_is_for_is_frozen_with_it(store: RunStore) -> None:
    """Spec review B1: approve "jest to 30", then have the run migrate something else."""
    held = awaiting(store)

    def refused() -> None:
        for changed in retargeted(store.get_run(RUN)):
            with pytest.raises(StoreError, match="cannot change"):
                store.save_run(changed, lease=held)

    refused()  # while a human reads the plan
    store.checkpoint(state(2, S.PAUSED_LIMIT, paused_at_state=S.AWAITING_APPROVAL), lease=held)
    refused()
    store.request_plan_decision(RUN, approve=True)
    store.checkpoint(state(3, S.PLANNED), lease=held)
    refused()  # and once it is approved
    branched = store.get_run(RUN).model_copy(update={"branch": "mpilot/other"})
    store.save_run(branched, lease=held)  # the rest of the run may still be filled in
    assert store.get_run(RUN) == branched


def test_the_target_may_be_filled_in_before_the_run_waits(store: RunStore) -> None:
    held = planned(store)
    for changed in retargeted(store.get_run(RUN)):
        store.save_run(changed, lease=held)
        assert store.get_run(RUN) == changed


def test_a_plan_may_change_until_the_run_starts_waiting(store: RunStore) -> None:
    held = planned(store)
    better = edited(plan(), description="better")
    store.put(better, lease=held)
    store.checkpoint(state(1, S.AWAITING_APPROVAL), lease=held)
    assert store.request_plan_decision(RUN, approve=True).plan_digest == better.digest


def test_a_run_cannot_wait_for_approval_of_nothing(store: RunStore) -> None:
    held = planned(store, stored=False)
    with pytest.raises(StoreError, match="no plan"):
        store.checkpoint(state(1, S.AWAITING_APPROVAL), lease=held)


def test_whether_approval_is_required_is_fixed_at_creation(store: RunStore) -> None:
    held = planned(store)
    lowered = store.get_run(RUN).model_copy(update={"approval_required": False})
    with pytest.raises(StoreError, match="approval_required"):
        store.save_run(lowered, lease=held)
    assert store.get_run(RUN).approval_required
    store.checkpoint(state(1, S.ANALYZED), lease=held)
    assert store.get_run(RUN).approval_required  # a checkpoint keeps it


def test_without_approve_plan_nothing_changes(store: RunStore) -> None:
    held = planned(store, approval_required=False, stored=False)
    store.checkpoint(state(1, S.BUMPED), lease=held)
    assert store.get_run(RUN).status is S.BUMPED
