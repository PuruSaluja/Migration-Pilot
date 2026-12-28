"""P3-04 (SPEC §7.4, C6): the pure transition table.

`EXPECTED` is written out by hand from §7.4, not taken from the code: every pair it does not
list must be refused, so an edge added or lost in the code fails here.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

import pytest

from mpilot.core.errors import IllegalTransition
from mpilot.core.types import RunId, exit_code_for
from mpilot.core.types import RunStatus as S
from mpilot.models.coordination import PlanDecision, RunControl, transition_problems
from mpilot.orchestrator.base import RunEvent as E
from mpilot.orchestrator.base import TransitionTable
from mpilot.orchestrator.states import RunTransitions

TABLE = RunTransitions()
RUN = RunId("run-1")
NOW = datetime(2026, 12, 28, tzinfo=UTC)

TERMINAL = {
    S.END_SUCCESS,
    S.END_BASELINE_RED,
    S.END_REJECTED,
    S.END_BUDGET_EXCEEDED,
    S.END_ERROR,
    S.END_ESCALATED,
    S.END_CANCELLED,
}

#: The §7.4 diagram, line by line.
DIAGRAM = {
    (S.INIT, E.CLONED): S.CLONED,
    (S.CLONED, E.ENV_DETECTED): S.ENV_DETECTED,
    (S.ENV_DETECTED, E.BASELINE_GREEN): S.BASELINE_OK,
    (S.ENV_DETECTED, E.BASELINE_RED): S.END_BASELINE_RED,
    (S.BASELINE_OK, E.ANALYZED): S.ANALYZED,
    (S.ANALYZED, E.PLANNED): S.PLANNED,
    (S.PLANNED, E.APPROVAL_REQUESTED): S.AWAITING_APPROVAL,
    (S.AWAITING_APPROVAL, E.PLAN_APPROVED): S.PLANNED,
    (S.AWAITING_APPROVAL, E.PLAN_REJECTED): S.END_REJECTED,
    (S.PLANNED, E.BUMPED): S.BUMPED,
    (S.BUMPED, E.CODEMODS_APPLIED): S.CODEMODS_APPLIED,
    (S.CODEMODS_APPLIED, E.REPAIR_STARTED): S.REPAIR_LOOP,
    (S.REPAIR_LOOP, E.VERIFY_GREEN): S.INTEGRITY_CHECK,
    (S.INTEGRITY_CHECK, E.INTEGRITY_PASSED): S.REVIEW,
    (S.INTEGRITY_CHECK, E.INTEGRITY_FAILED): S.REPAIR_LOOP,
    (S.REVIEW, E.CRITIC_REVISE): S.REPAIR_LOOP,
    (S.REVIEW, E.PR_OPENED): S.PR_OPENED,
    (S.REVIEW, E.FINISHED): S.END_SUCCESS,  # --no-pr
    (S.PR_OPENED, E.FINISHED): S.END_SUCCESS,
    (S.ESCALATED, E.REPORT_WRITTEN): S.END_ESCALATED,
}
MAY_ESCALATE = {
    S.ENV_DETECTED,
    S.BASELINE_OK,
    S.ANALYZED,
    S.PLANNED,
    S.BUMPED,
    S.CODEMODS_APPLIED,
    S.REPAIR_LOOP,
    S.INTEGRITY_CHECK,
    S.REVIEW,
}
#: "any -> ...": every state that has not ended.
FROM_ANY = {
    E.BUDGET_EXCEEDED: S.END_BUDGET_EXCEEDED,
    E.FAILED: S.END_ERROR,
    E.CANCELLED: S.END_CANCELLED,
}
LIVE = set(S) - TERMINAL

EXPECTED = {
    **DIAGRAM,
    **{(s, E.ESCALATE): S.ESCALATED for s in MAY_ESCALATE},
    **{(s, e): to for s in LIVE for e, to in FROM_ANY.items()},
    **{(s, E.USAGE_LIMIT): S.PAUSED_LIMIT for s in LIVE - {S.PAUSED_LIMIT}},
}
RESUMABLE = LIVE - {S.PAUSED_LIMIT}


def reachable(start: S, *, without: Iterable[tuple[S, E]] = ()) -> set[S]:
    """States the real table leads to from `start`, never taking the edges in `without`. A
    resume goes back where the run was, so it opens no new way."""
    skip, seen, todo = set(without), {start}, [start]
    while todo:
        state = todo.pop()
        for event in TABLE.events_from(state) - {E.RESUMED}:
            if (state, event) in skip:
                continue
            after = TABLE.next_state(state, event)
            if after not in seen:
                seen.add(after)
                todo.append(after)
    return seen


def test_it_is_a_transition_table() -> None:
    assert isinstance(TABLE, TransitionTable)


@pytest.mark.parametrize(("state", "event"), [(s, e) for s in S for e in E if e is not E.RESUMED])
def test_every_pair_goes_where_the_spec_says_or_is_refused(state: S, event: E) -> None:
    if (state, event) in EXPECTED:
        assert TABLE.next_state(state, event) is EXPECTED[state, event]
        assert event in TABLE.events_from(state)
    else:
        with pytest.raises(IllegalTransition, match=f"{state}.*{event}"):
            TABLE.next_state(state, event)
        assert event not in TABLE.events_from(state)


@pytest.mark.parametrize("state", sorted(TERMINAL))
def test_nothing_leaves_a_terminal_state(state: S) -> None:
    assert state.is_terminal
    assert TABLE.events_from(state) == frozenset()


def test_every_event_is_used() -> None:
    """An event without an edge would be a trap for the driver."""
    assert {e for s in S for e in TABLE.events_from(s)} == set(E)


# ---------------------------------------------------------------- pause and resume


@pytest.mark.parametrize("state", sorted(RESUMABLE))
def test_a_pause_returns_to_the_state_it_left(state: S) -> None:
    assert TABLE.next_state(state, E.USAGE_LIMIT) is S.PAUSED_LIMIT
    assert TABLE.next_state(S.PAUSED_LIMIT, E.RESUMED, paused_at=state) is state


@pytest.mark.parametrize("paused_at", [None, S.PAUSED_LIMIT, *sorted(TERMINAL)])
def test_a_resume_needs_a_state_to_return_to(paused_at: S | None) -> None:
    with pytest.raises(IllegalTransition, match="paused in"):
        TABLE.next_state(S.PAUSED_LIMIT, E.RESUMED, paused_at=paused_at)


@pytest.mark.parametrize("state", sorted(set(S) - {S.PAUSED_LIMIT}))
@pytest.mark.parametrize("paused_at", [None, S.REPAIR_LOOP])
def test_only_a_paused_run_resumes(state: S, paused_at: S | None) -> None:
    with pytest.raises(IllegalTransition):
        TABLE.next_state(state, E.RESUMED, paused_at=paused_at)


@pytest.mark.parametrize(("state", "event"), sorted(EXPECTED))
def test_paused_at_is_refused_with_any_other_event(state: S, event: E) -> None:
    with pytest.raises(IllegalTransition, match="only for RESUMED"):
        TABLE.next_state(state, event, paused_at=S.REVIEW)


def test_a_paused_run_can_only_resume_or_end() -> None:
    assert TABLE.events_from(S.PAUSED_LIMIT) == {E.RESUMED, *FROM_ANY}


# ---------------------------------------------------------------- what the graph guarantees


def test_every_state_is_reached_and_every_run_can_end() -> None:
    assert reachable(S.INIT) == set(S)
    for state in LIVE - {S.PAUSED_LIMIT}:
        assert reachable(state) & TERMINAL


@pytest.mark.parametrize(
    "edge",
    [
        (S.ENV_DETECTED, E.BASELINE_GREEN),
        (S.PLANNED, E.BUMPED),
        (S.REPAIR_LOOP, E.VERIFY_GREEN),
        (S.INTEGRITY_CHECK, E.INTEGRITY_PASSED),
    ],
)
def test_no_success_around_the_baseline_the_bump_verify_or_the_gate(edge: tuple[S, E]) -> None:
    assert S.END_SUCCESS in reachable(S.INIT)
    after = reachable(S.INIT, without=[edge])
    assert not after & {S.END_SUCCESS, S.PR_OPENED}


@pytest.mark.parametrize("back", [E.INTEGRITY_FAILED, E.CRITIC_REVISE])
def test_an_edit_after_the_gate_passes_the_whole_gate_again(back: E) -> None:
    """§7.4 rule 1: from REPAIR_LOOP the only way to a PR is a new INTEGRITY_CHECK."""
    state = S.INTEGRITY_CHECK if back is E.INTEGRITY_FAILED else S.REVIEW
    after = TABLE.next_state(state, back)
    assert after is S.REPAIR_LOOP
    passed = (S.INTEGRITY_CHECK, E.INTEGRITY_PASSED)
    assert not reachable(after, without=[passed]) & {S.REVIEW, S.PR_OPENED, S.END_SUCCESS}


def test_an_escalated_run_never_becomes_a_success() -> None:
    assert reachable(S.ESCALATED) & {S.REPAIR_LOOP, S.REVIEW, S.PR_OPENED, S.END_SUCCESS} == set()


def test_a_rejected_plan_changes_nothing() -> None:
    """The bump needs an approval once one was asked for."""
    approved = (S.AWAITING_APPROVAL, E.PLAN_APPROVED)
    assert S.BUMPED not in reachable(S.AWAITING_APPROVAL, without=[approved])


@pytest.mark.parametrize("event", sorted(TABLE.events_from(S.AWAITING_APPROVAL)))
def test_the_store_asks_for_a_decision_exactly_where_the_table_uses_one(event: E) -> None:
    """CP-1: the table and `transition_problems` (which refuses the checkpoint) agree."""
    after = TABLE.next_state(S.AWAITING_APPROVAL, event)
    needs = {E.PLAN_APPROVED: PlanDecision.APPROVE, E.PLAN_REJECTED: PlanDecision.REJECT}
    if event is E.USAGE_LIMIT:
        after = S.AWAITING_APPROVAL  # a pause counts as the state it paused in
    digest = "d" * 64
    undecided = transition_problems(
        after,
        S.AWAITING_APPROVAL,
        RunControl(run_id=RUN),
        approval_required=True,
        plan_digest=digest,
    )
    assert bool(undecided) == (event in needs or event is E.CANCELLED)
    if event in needs:
        for decision in PlanDecision:
            control = RunControl(
                run_id=RUN, plan_decision=decision, plan_decided_at=NOW, plan_digest=digest
            )
            problems = transition_problems(
                after, S.AWAITING_APPROVAL, control, approval_required=True, plan_digest=digest
            )
            assert bool(problems) == (decision is not needs[event])


def test_every_ending_has_an_exit_code() -> None:
    for state in reachable(S.INIT) & (TERMINAL | {S.PAUSED_LIMIT}):
        assert exit_code_for(state) is not None
