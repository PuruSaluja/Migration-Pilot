"""The pure §7.4 transition table (P3-04; C6).

The states up to CODEMODS_APPLIED name what is done (AWAITING_APPROVAL aside): BUMPED means the
bump is applied, so the bump runs in PLANNED, and one that cannot be resolved escalates from
there. The table knows only (state, event). What has
to be counted or looked up (a second gate failure, a second revise, whether a plan needs an
approval) is the driver's, which picks the event, and the store's, which refuses the checkpoint.

- An approved plan goes back to PLANNED, not on to BUMPED: nothing has been bumped yet, and a
  crash in BUMPED would resume with the codemods.
- An approving Critic has no event: the run stays in REVIEW until the PR is open (PR_OPENED) or,
  with `--no-pr`, until it finishes (FINISHED).
- ESCALATE is legal wherever repository code runs or a plan is made or carried out: from
  ENV_DETECTED (a baseline that cannot be judged, C7) to REVIEW. Not before there is an
  environment (nothing was tried yet: FAILED), not while a human decides (CP-1), and not once
  the PR is open.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from mpilot.core.errors import IllegalTransition
from mpilot.core.types import RunStatus as S
from mpilot.orchestrator.base import RunEvent as E

_DIAGRAM: Final[Mapping[S, Mapping[E, S]]] = {
    S.INIT: {E.CLONED: S.CLONED},
    S.CLONED: {E.ENV_DETECTED: S.ENV_DETECTED},
    S.ENV_DETECTED: {
        E.BASELINE_GREEN: S.BASELINE_OK,
        E.BASELINE_RED: S.END_BASELINE_RED,
        E.ESCALATE: S.ESCALATED,
    },
    S.BASELINE_OK: {E.ANALYZED: S.ANALYZED, E.ESCALATE: S.ESCALATED},
    S.ANALYZED: {E.PLANNED: S.PLANNED, E.ESCALATE: S.ESCALATED},
    S.PLANNED: {
        E.APPROVAL_REQUESTED: S.AWAITING_APPROVAL,
        E.BUMPED: S.BUMPED,
        E.ESCALATE: S.ESCALATED,
    },
    S.AWAITING_APPROVAL: {E.PLAN_APPROVED: S.PLANNED, E.PLAN_REJECTED: S.END_REJECTED},
    S.BUMPED: {E.CODEMODS_APPLIED: S.CODEMODS_APPLIED, E.ESCALATE: S.ESCALATED},
    S.CODEMODS_APPLIED: {E.REPAIR_STARTED: S.REPAIR_LOOP, E.ESCALATE: S.ESCALATED},
    S.REPAIR_LOOP: {E.VERIFY_GREEN: S.INTEGRITY_CHECK, E.ESCALATE: S.ESCALATED},
    S.INTEGRITY_CHECK: {
        E.INTEGRITY_PASSED: S.REVIEW,
        E.INTEGRITY_FAILED: S.REPAIR_LOOP,
        E.ESCALATE: S.ESCALATED,
    },
    S.REVIEW: {
        E.CRITIC_REVISE: S.REPAIR_LOOP,
        E.PR_OPENED: S.PR_OPENED,
        E.FINISHED: S.END_SUCCESS,
        E.ESCALATE: S.ESCALATED,
    },
    S.PR_OPENED: {E.FINISHED: S.END_SUCCESS},
    S.ESCALATED: {E.REPORT_WRITTEN: S.END_ESCALATED},
    S.PAUSED_LIMIT: {},
}

#: "any -> ...": from every state that has not ended.
_FROM_ANY: Final[Mapping[E, S]] = {
    E.BUDGET_EXCEEDED: S.END_BUDGET_EXCEEDED,
    E.FAILED: S.END_ERROR,
    E.CANCELLED: S.END_CANCELLED,
}


def _edges() -> Mapping[tuple[S, E], S]:
    edges: dict[tuple[S, E], S] = {}
    for state, row in _DIAGRAM.items():
        edges.update({(state, event): after for event, after in {**row, **_FROM_ANY}.items()})
        if state is not S.PAUSED_LIMIT:
            edges[state, E.USAGE_LIMIT] = S.PAUSED_LIMIT
    return MappingProxyType(edges)


#: Every edge but RESUMED, whose target is the state the run paused in.
EDGES: Final = _edges()


class RunTransitions:
    """`TransitionTable` for a run."""

    def next_state(self, state: S, event: E, *, paused_at: S | None = None) -> S:
        if state is S.PAUSED_LIMIT and event is E.RESUMED:
            if paused_at is None or paused_at.is_terminal or paused_at is S.PAUSED_LIMIT:
                raise IllegalTransition(f"RESUMED needs the state the run paused in: {paused_at}")
            return paused_at
        if paused_at is not None:
            raise IllegalTransition(f"paused_at is only for RESUMED, not {state} --{event}-->")
        try:
            return EDGES[state, event]
        except KeyError:
            raise IllegalTransition(f"no edge {state} --{event}-->") from None

    def events_from(self, state: S) -> frozenset[E]:
        events = {event for (source, event) in EDGES if source is state}
        return frozenset(events | {E.RESUMED} if state is S.PAUSED_LIMIT else events)
