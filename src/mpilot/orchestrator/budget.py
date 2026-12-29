"""The run's budget (SPEC NFR-1..3, H7, B2; P3-05c, completed by P4-16).

`RunBudget` enforces what a run without a model needs: the time cap, on the real clock, and the
attempt caps. Everything about a model call is refused until P4-16 builds it (B2): a call that
nobody counts must not be possible.
"""

from __future__ import annotations

from typing import NoReturn

from mpilot.agents.runtime import BudgetGuard
from mpilot.core.clock import Clock
from mpilot.core.errors import AttemptCapError, BudgetExceededError
from mpilot.core.types import LLMCallId, StepId, Usage
from mpilot.models.domain import Budgets
from mpilot.models.state import BudgetState
from mpilot.orchestrator.base import AttemptNumbers, BudgetManager, CallEstimate


def _no_model_calls() -> NoReturn:
    raise NotImplementedError("model calls need the token and turn budget (P4-16)")


class RunBudget:
    """`BudgetManager` that starts from a checkpoint's `state`. Time counts from now on."""

    def __init__(self, budgets: Budgets, state: BudgetState, clock: Clock) -> None:
        self._budgets = budgets
        self._state = state
        self._clock = clock
        self._since: float | None = clock.monotonic()  # None while paused

    def state(self) -> BudgetState:
        return self._state.model_copy(update={"active_seconds": self._active_seconds()})

    def _active_seconds(self) -> float:
        running = 0.0 if self._since is None else self._clock.monotonic() - self._since
        return self._state.active_seconds + running

    # -- time (NFR-2)

    def pause(self) -> None:
        self._state = self.state()
        self._since = None

    def resume(self) -> None:
        if self._since is None:
            self._since = self._clock.monotonic()

    def check_time(self) -> None:
        if self._active_seconds() > self._budgets.minutes_cap * 60:
            raise BudgetExceededError(f"the run took over {self._budgets.minutes_cap} minutes")

    def record_sandbox_seconds(self, seconds: float) -> None:
        spent = self._state.spent
        total = spent.model_copy(update={"sandbox_seconds": spent.sandbox_seconds + seconds})
        self._state = self._state.model_copy(update={"spent": total})

    # -- attempts (NFR-3)

    def start_attempt(self, step_id: StepId) -> AttemptNumbers:
        caps, state = self._budgets, self._state
        on_step = state.attempts_by_step.get(step_id, 0)
        if on_step >= caps.max_attempts_step:
            raise AttemptCapError(f"{on_step} attempts on step {step_id}")
        if state.attempts_total >= caps.max_attempts_run:
            raise AttemptCapError(f"{state.attempts_total} attempts in the run")
        self._state = state.model_copy(
            update={
                "attempts_by_step": {**state.attempts_by_step, step_id: on_step + 1},
                "attempts_total": state.attempts_total + 1,
            }
        )
        return AttemptNumbers(n=self._state.attempts_total, n_in_step=on_step + 1)

    # -- model calls (P4-16)

    def precheck(self, call_id: LLMCallId, est: CallEstimate) -> int:
        _no_model_calls()

    def guard(self, call_id: LLMCallId) -> BudgetGuard:
        _no_model_calls()

    def record_call(
        self, call_id: LLMCallId, usage: Usage, turns: int, api_equiv_usd: float
    ) -> None:
        _no_model_calls()


def _static_conformance(budget: RunBudget) -> BudgetManager:
    return budget
