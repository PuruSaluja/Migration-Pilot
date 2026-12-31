"""The work of each state (INIT to BASELINE_OK, the bump, and the escalation report).

A handler is run again from its start after a crash (`context.py`), so each is written to be:
what it stores before its state change is either replaced (the run's fields) or found and used
again (the baseline, which a run has exactly one of).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from mpilot.core.errors import InputError, MpilotError
from mpilot.core.types import FailureCategory, RunStatus
from mpilot.knowledge.goal import build_spec
from mpilot.models.artifacts import EscalationReport
from mpilot.models.domain import Baseline, EnvProfile, Run
from mpilot.orchestrator.base import EventKind, RunEvent
from mpilot.orchestrator.bench import RunBench, in_thread
from mpilot.orchestrator.context import Handler, RunContext, StepResult
from mpilot.orchestrator.machine import goal_flags
from mpilot.policy.gate import TreeReader
from mpilot.vcs.base import phase_ref
from mpilot.verify.baseline import run_baseline
from mpilot.verify.bump import BumpError, bump
from mpilot.verify.sandbox_io import UnreadableError

type Ctx = RunContext[RunBench]


def _warn(ctx: Ctx, warnings: Sequence[str]) -> None:
    """Into the run's log (`mpilot logs`), so they are not lost with this process."""
    for message in warnings:
        ctx.publish(EventKind.LOG, {"level": "warning", "message": message})


async def intake_repository(ctx: Ctx) -> StepResult:
    """INIT -> CLONED (FR-2)."""
    req = ctx.run.request
    if not (req.goal or req.package or req.replace):
        raise InputError("fixing a bot's pull request is not supported yet: give a goal (FR-19)")
    result = await ctx.bench.clone(req)
    # GitHub's own name for it: the request may use an old one.
    url = req.repo if result.repo is None else f"https://github.com/{result.repo.slug}"
    ctx.save_run(base_sha=result.base_sha, repo_url=url)
    _warn(ctx, result.warnings)
    return StepResult(RunEvent.CLONED)


async def detect_environment(ctx: Ctx) -> StepResult:
    """CLONED -> ENV_DETECTED (FR-3), and what the goal means in that ecosystem (FR-1): an
    unknown package is found here, before a baseline that may take an hour."""
    req = ctx.run.request
    found = await ctx.bench.detect(req)
    spec = await build_spec(
        req.goal or "",
        goal_flags(req),
        ecosystem=found.profile.language,
        registry=ctx.bench.host.registry,
    )
    ctx.save_run(env=found.profile, spec=spec)
    _warn(ctx, found.warnings)
    return StepResult(RunEvent.ENV_DETECTED)


def _environment(run: Run) -> EnvProfile:
    if run.env is None:
        raise MpilotError(f"run {run.id} has no recorded environment")
    return run.env


async def measure_baseline(ctx: Ctx) -> StepResult:
    """ENV_DETECTED -> BASELINE_OK, or the end of the run (FR-4)."""
    stored = ctx.store.rows(ctx.run_id, Baseline)
    baseline = stored[0] if stored else await _run_baseline(ctx)
    rows = baseline.runs  # with the state change, so exactly once
    why = "; ".join(p.message for p in baseline.problems)
    match baseline.end_status():
        case None:
            return StepResult(RunEvent.BASELINE_GREEN, rows=rows)
        case RunStatus.END_BASELINE_RED:
            return StepResult(RunEvent.BASELINE_RED, why, rows=rows)
        case _:  # it could not be judged (§7.4): about how the repository tests, not our work
            return StepResult(RunEvent.ESCALATE, why, FailureCategory.TEST_INFRA, rows=rows)


async def _run_baseline(ctx: Ctx) -> Baseline:
    run, bench, config = ctx.run, ctx.bench, ctx.bench.host.config
    env = _environment(run)
    detection = await bench.detect(run.request, env)
    sandbox, workspace = await bench.sandbox(env)
    began = ctx.clock.monotonic()
    try:
        baseline = await run_baseline(
            sandbox,
            workspace,
            detection,
            bench.base_tree,
            run_id=run.id,
            runs=config.baseline.runs,
            max_flaky_pct=config.baseline.max_flaky_pct,
            allow_downloads=frozenset(config.sandbox.allow_downloads),
        )
    except UnreadableError as exc:
        raise MpilotError(f"the checkout cannot be read: {exc}") from exc
    finally:
        ctx.budget.record_sandbox_seconds(ctx.clock.monotonic() - began)
    ctx.put(baseline)
    return baseline


async def bump_dependencies(ctx: Ctx) -> StepResult:
    """PLANNED -> BUMPED, with a host snapshot of the result, or ESCALATED (FR-8)."""
    run, bench, config = ctx.run, ctx.bench, ctx.bench.host.config
    env = _environment(run)
    if run.spec is None:
        raise MpilotError(f"run {run.id} has no recorded migration")
    detection = await bench.detect(run.request, env)
    if detection.node is None or env.package_manager != "npm":
        raise MpilotError(f"bumping with {env.package_manager} is not supported yet")
    sandbox, workspace = await bench.sandbox(env)
    ref = phase_ref(RunStatus.BUMPED)

    async def record() -> TreeReader:
        return bench.mirror.tree_reader((await bench.snapshot(ref)).commit)

    began = ctx.clock.monotonic()
    try:
        done = await bump(
            sandbox,
            workspace,
            detection,
            bench.base_tree,
            run.spec,
            record=record,
            allow_downloads=frozenset(config.sandbox.allow_downloads),
        )
    except BumpError as exc:
        return StepResult(RunEvent.ESCALATE, str(exc), exc.category)
    finally:
        ctx.budget.record_sandbox_seconds(ctx.clock.monotonic() - began)
    await bench.snapshot(ref)  # with the new lockfile
    for change in done.changes:
        ctx.publish(EventKind.LOG, {"level": "info", "message": change})
    _warn(ctx, done.warnings)
    return StepResult(RunEvent.BUMPED, changes={"latest_snapshot_ref": ref})


async def write_report(ctx: Ctx) -> StepResult:
    """ESCALATED -> END_ESCALATED (FR-17): why, for the owner. P5-14 adds the failing tests, the
    hypotheses and the budget."""
    cause = ctx.last.escalation
    if cause is None:
        raise MpilotError("the escalation has no recorded cause")
    run = ctx.run
    text = (
        f"# MigrationPilot stopped: {cause.category}\n\n"
        f"Run `{run.id}` on {run.repo_url} needs a person.\n\n"
        f"{cause.reason}\n\n"
        "No pull request was opened.\n"
    )
    ctx.put(
        EscalationReport(
            run_id=run.id, category=cause.category, report_md=text, created_at=ctx.clock.now()
        )
    )
    path = ctx.bench.run_dir / "report.md"
    await in_thread(lambda: path.write_text(text, encoding="utf-8"))
    return StepResult(RunEvent.REPORT_WRITTEN)


#: What this version can do. A run that reaches another state ends there and says so.
HANDLERS: Final[Mapping[RunStatus, Handler[RunBench]]] = {
    RunStatus.INIT: intake_repository,
    RunStatus.CLONED: detect_environment,
    RunStatus.ENV_DETECTED: measure_baseline,
    RunStatus.PLANNED: bump_dependencies,
    RunStatus.ESCALATED: write_report,
}
