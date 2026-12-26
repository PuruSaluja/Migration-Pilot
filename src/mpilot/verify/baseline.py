"""The baseline (SPEC FR-4, §11.2, §9.5): what the unmodified repository does.

`run_baseline` installs, builds, typechecks and runs the tests several times on a fresh
checkout, then records what later verification is judged against: P0 (the tests that pass in
every run), the flaky ones, the executed count, the hash of every test file and jest's
resolved config. It never edits the repository. It does not raise for a repository that
cannot be used: `Baseline.problems` says why, `Baseline.end_status()` how the run ends.

Commands come from the `EnvProfile` and run with `sh -c` from the workspace root; only the
install has the registry. Results come from the JUnit report where the runner can write one,
otherwise from the whole output, redirected to a file so that no tail is cut. The files the
baseline asks for are read while the sandbox is frozen and removed inside it, so the host
writes nothing to the workspace.

The rules that decide (`judge`) are pure:
- a timed-out suite, a run whose exit code contradicts its results, or a test that fails in
  every run makes the repository red;
- a run with no readable result, or no executed test, is no baseline;
- without the names of the passed tests there is no P0, so the baseline cannot be used;
- a test with mixed results is flaky and left out of P0; more than `max_flaky_pct` of them
  is red.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from mpilot.core.errors import PathEscapeError
from mpilot.core.types import NetworkMode, RunId
from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import ArtifactRules
from mpilot.models.coordination import Lease
from mpilot.models.domain import (
    Baseline,
    BaselineProblem,
    BaselineStop,
    TestResult,
    TestStage,
    VerifyStage,
    VerifyStageResult,
)
from mpilot.orchestrator.base import RunStore
from mpilot.policy.gate import TreeReader
from mpilot.policy.runner_config import (
    MAX_OUTPUT_BYTES,
    ResolvedConfig,
    ShowConfigError,
    parse_jest_show_config,
)
from mpilot.policy.test_files import hash_test_files
from mpilot.policy.test_scan import build_classifier
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace
from mpilot.verify.junit import MAX_JUNIT_BYTES, JunitParseError, parse_junit
from mpilot.verify.results import ParsedTests, Runner, to_test_result
from mpilot.verify.testlog import MAX_LOG_CHARS, LogParseError, parse_log

#: NFR-2: the longest one command of the baseline may take.
STAGE_TIMEOUT_S: Final = 20 * 60
#: Files the baseline has commands write at the workspace root (a free name is chosen when
#: the repository already has one of these).
REPORT_FILE: Final = "mpilot-junit.xml"
LOG_FILE: Final = "mpilot-test.log"
SHOW_CONFIG_FILE: Final = "mpilot-show-config.json"
#: Untracked folders the workspace walks leave out: what an install creates.
INSTALLED_DIRS: Final = frozenset({"node_modules", ".venv", "__pycache__"})
_LOG_TAIL_CHARS: Final = 4000
_MAX_NAMED: Final = 10
_MAX_WARNINGS: Final = 200
#: `CI=true` keeps runners from watching, and jest from writing missing snapshots.
_ENV: Final = {"CI": "true"}


# ---------------------------------------------------------------- the judging rules


@dataclass(frozen=True)
class RunRecord:
    """One test run, as judged."""

    result: TestResult
    exit_code: int
    ids_known: bool = True  # every passed test is named in `result.passed_ids`
    unreadable: str | None = None  # why there is no result
    timed_out: bool = False


@dataclass(frozen=True)
class Verdict:
    passing: frozenset[str] = frozenset()  # P0
    flaky: frozenset[str] = frozenset()
    problems: list[BaselineProblem] = field(default_factory=list)


def _stop(kind: BaselineStop, message: str) -> BaselineProblem:
    return BaselineProblem(kind=kind, message=message)


def _named(ids: frozenset[str]) -> str:
    shown = sorted(ids)[:_MAX_NAMED]
    more = len(ids) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more else "")


def _verdict_of(kind: BaselineStop, message: str) -> Verdict:
    return Verdict(problems=[_stop(kind, message)])


def judge(runs: Sequence[RunRecord], *, max_flaky_pct: float = 5.0) -> Verdict:
    """P0, the flaky tests and what is wrong, from the baseline's test runs (FR-4)."""
    if any(r.timed_out for r in runs):
        return _verdict_of(BaselineStop.TESTS_RED, "the test command timed out")
    for run in runs:
        if run.unreadable is not None:
            return _verdict_of(
                BaselineStop.NO_RESULTS, f"a test run left no readable result: {run.unreadable}"
            )
    for run in runs:
        failing = run.result.failed + run.result.errors
        if run.exit_code != 0 and not failing:
            return _verdict_of(
                BaselineStop.TESTS_RED,
                f"the test command exited with {run.exit_code} but named no failing test",
            )
        if run.exit_code == 0 and failing:
            return _verdict_of(
                BaselineStop.TESTS_RED,
                f"the test command exited with 0 but reports {failing} failing tests",
            )
    if not all(r.ids_known for r in runs):
        if any(r.exit_code != 0 for r in runs):
            return _verdict_of(
                BaselineStop.TESTS_RED,
                "tests failed, and the output does not name the passed tests, so a flaky test "
                "cannot be told from a failing one",
            )
        return _verdict_of(
            BaselineStop.PASSED_IDS_UNKNOWN,
            "the test output does not name the tests that passed: set [detect].test_cmd to a "
            "command with a verbose reporter (pytest -v, jest --verbose, "
            "vitest --reporter=verbose, unittest -v)",
        )
    if max(r.result.executed_count for r in runs) == 0:
        return _verdict_of(BaselineStop.NO_TESTS, "the test command executed no test")
    passing = frozenset.intersection(*(r.result.passed_ids for r in runs))
    always = frozenset.intersection(*(r.result.failed_ids for r in runs))
    seen = frozenset.union(*(r.result.passed_ids | r.result.failed_ids for r in runs))
    flaky = seen - passing - always
    problems = []
    if always:
        problems.append(
            _stop(
                BaselineStop.TESTS_RED,
                f"{len(always)} tests fail in every run: {_named(always)}",
            )
        )
    if len(flaky) * 100 > max_flaky_pct * len(seen):
        problems.append(
            _stop(
                BaselineStop.TOO_FLAKY,
                f"{len(flaky)} of {len(seen)} tests are flaky, more than {max_flaky_pct:g}%: "
                f"{_named(flaky)}",
            )
        )
    return Verdict(passing=passing, flaky=flaky, problems=problems)


# ---------------------------------------------------------------- the pipeline


def _free_name(name: str, paths: frozenset[str]) -> str:
    """`name`, or `name` with a number, so that nothing of the repository is touched."""
    stem, dot, suffix = name.rpartition(".")
    candidate, n = name, 0
    while candidate in paths or any(p.startswith(candidate + "/") for p in paths):
        n += 1
        candidate = f"{stem}-{n}{dot}{suffix}"
    return candidate


async def _sh(
    sb: Sandbox,
    command: str,
    *,
    network: NetworkMode = NetworkMode.NONE,
    env: dict[str, str] | None = None,
) -> ExecResult:
    return await sb.exec(["sh", "-c", command], network=network, timeout_s=STAGE_TIMEOUT_S, env=env)


async def _remove(sb: Sandbox, name: str) -> None:
    """Remove a file the baseline asked for, inside the sandbox (`name` is one of ours)."""
    await _sh(sb, f"rm -f {name}")


async def _take(sb: Sandbox, ws: Workspace, name: str, max_bytes: int) -> str | None:
    """The text of `name` (None if it is absent), which is then removed. Raises
    `PathEscapeError` for a link or a file over `max_bytes`."""
    try:
        async with sb.frozen():
            try:
                blob = ws.read_blob(name, max_bytes=max_bytes)
            except FileNotFoundError:
                return None
        if blob.mode == "120000":
            raise PathEscapeError(f"{name} is a symlink")
        return blob.data.decode("utf-8", "replace")
    finally:
        await _remove(sb, name)


def _stage_result(stage: VerifyStage, res: ExecResult) -> VerifyStageResult:
    output = f"{res.stdout_tail}\n{res.stderr_tail}".strip()
    return VerifyStageResult(
        stage=stage,
        passed=res.exit_code == 0,
        exit_code=res.exit_code,
        duration_s=res.duration_s,
        log_tail=output[-_LOG_TAIL_CHARS:],
    )


async def _resolved_config(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    paths: frozenset[str],
    warnings: list[str],
) -> ResolvedConfig | None:
    """jest's own resolved config (§11.2), asked right after the install and before any other
    repository code runs; None when there is no safe way to ask, or no usable answer."""
    command = detection.show_config()
    if command is None:
        return None
    target = _free_name(SHOW_CONFIG_FILE, paths)
    await _remove(sb, target)
    res = await _sh(sb, f"{{\n{command}\n}} > {target}", env=dict(_ENV))
    try:
        output = await _take(sb, ws, target, MAX_OUTPUT_BYTES)
        return parse_jest_show_config(
            output or "", paths, command=detection.profile.test_cmd, exit_code=res.exit_code
        )
    except (PathEscapeError, ShowConfigError) as exc:
        warnings.append(
            f"jest --showConfig could not be used ({exc}): setup files come from the static "
            "reading only"
        )
        return None


def _runner_of(detection: EnvDetection) -> Runner | None:
    """The runner detection found, if the judged command is the one it was found for."""
    if detection.profile.test_cmd != detection.heuristic_test_cmd:
        return None
    found = detection.node or detection.python
    name = found.test_runner.value if found and found.test_runner else None
    return Runner(name) if name in {r.value for r in Runner} else None


async def _test_run(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    paths: frozenset[str],
    run_id: RunId,
) -> tuple[RunRecord, ParsedTests | None]:
    """One run of the test command: from its JUnit report, else from its whole output."""
    command = detection.profile.test_cmd
    runner = _runner_of(detection)
    report = _free_name(REPORT_FILE, paths)
    junit = detection.junit(report)
    parsed: ParsedTests | None = None
    why = ""
    junit_path: str | None = None
    if junit is not None and runner is not None:
        await _remove(sb, report)
        res = await _sh(sb, junit.cmd, env={**_ENV, **junit.env})
        try:
            xml = await _take(sb, ws, report, MAX_JUNIT_BYTES)
            if xml is None:
                why = "no JUnit report was written"
            else:
                parsed = parse_junit(xml.encode(), runner)
                junit_path = report
        except (PathEscapeError, JunitParseError) as exc:
            why = str(exc)
        if parsed is None:
            try:
                parsed = parse_log(
                    f"{res.stdout_tail}\n{res.stderr_tail}",
                    runner=runner,
                    command=command,
                    truncated=res.truncated,
                )
            except LogParseError as exc:
                why = f"{why}; {exc}"
    else:
        target = _free_name(LOG_FILE, paths)
        await _remove(sb, target)
        res = await _sh(sb, f"{{\n{command}\n}} > {target} 2>&1", env=dict(_ENV))
        try:
            output = await _take(sb, ws, target, MAX_LOG_CHARS)
            parsed = parse_log(output or "", runner=runner, command=command)
        except (PathEscapeError, LogParseError) as exc:
            why = str(exc)
    if res.killed_disk_limit:
        parsed, why = None, "the command was stopped at the disk limit"
    if parsed is None:
        result = TestResult(
            run_id=run_id,
            stage=TestStage.BASELINE,
            passed=0,
            failed=0,
            skipped=0,
            errors=0,
            duration_s=res.duration_s,
        )
    else:
        result = to_test_result(
            parsed,
            run_id=run_id,
            stage=TestStage.BASELINE,
            duration_s=res.duration_s,
            junit_path=junit_path,
        )
    record = RunRecord(
        result=result,
        exit_code=res.exit_code,
        ids_known=parsed is None or parsed.passed_ids_known,
        unreadable=None if parsed is not None else why,
        timed_out=res.timed_out,
    )
    return record, parsed


def _unique(messages: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(messages))[:_MAX_WARNINGS]


async def run_baseline(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    tree: TreeReader,
    *,
    run_id: RunId,
    runs: int = 3,
    max_flaky_pct: float = 5.0,
) -> Baseline:
    """`Verifier.baseline` (see `verify/base.py`)."""
    env = detection.profile
    paths = tree.paths()
    rules = ArtifactRules(fixed_dirs=INSTALLED_DIRS, tracked=paths)
    async with sb.frozen():
        checkout = ws.walk_tree(rules)  # the test files' hashes: before anything runs

    stages = [
        _stage_result(
            VerifyStage.INSTALL,
            await _sh(sb, env.install_cmd, network=NetworkMode.REGISTRY),
        )
    ]
    warnings = list(sb.warnings)
    resolved: ResolvedConfig | None = None
    if stages[0].passed:
        resolved = await _resolved_config(sb, ws, detection, paths, warnings)
    for stage, command in (
        (VerifyStage.BUILD, env.build_cmd),
        (VerifyStage.TYPECHECK, env.typecheck_cmd),
    ):
        if command is not None and stages[-1].passed:
            stages.append(_stage_result(stage, await _sh(sb, command, env=dict(_ENV))))
    if not stages[-1].passed:
        failed = stages[-1]
        return Baseline(
            run_id=run_id,
            stages=stages,
            passing_ids=frozenset(),
            flaky_ids=frozenset(),
            test_file_hashes={},
            test_count=0,
            problems=[
                _stop(
                    BaselineStop.STAGE_RED,
                    f"{failed.stage.value} failed with exit code {failed.exit_code}",
                )
            ],
            warnings=_unique(warnings),
        )

    records: list[RunRecord] = []
    results: list[ParsedTests] = []
    for _ in range(runs):
        record, parsed = await _test_run(sb, ws, detection, paths, run_id)
        records.append(record)
        if parsed is not None:
            results.append(parsed)
            if parsed.duplicate_ids:
                warnings.append(
                    f"test IDs reported more than once: {_named(frozenset(parsed.duplicate_ids))}"
                )
            warnings.extend(parsed.warnings)
        if record.timed_out:
            break  # another run would take as long and decide nothing

    built = build_classifier(tree, results, resolved=resolved, test_cmd=env.test_cmd)
    warnings.extend(str(w) for w in built.warnings)
    hashes = {p: h for p, h in hash_test_files(checkout, built.classifier).items() if p in paths}
    try:
        async with sb.frozen():
            after = ws.walk_tree(rules)
        changed = frozenset(p for p in hashes if after.entries.get(p) != checkout.entries[p])
        if changed:
            warnings.append(f"the test run changed test files: {_named(changed)}")
    except PathEscapeError as exc:
        warnings.append(f"the workspace could not be read again after the tests: {exc}")

    verdict = judge(records, max_flaky_pct=max_flaky_pct)
    problems = list(verdict.problems)
    if built.blocking:
        problems.append(
            _stop(
                BaselineStop.CLASSIFIER_BLOCKING,
                "test code may have been missed: "
                + "; ".join(str(w) for w in built.blocking[:_MAX_NAMED]),
            )
        )
    return Baseline(
        run_id=run_id,
        stages=stages,
        runs=[r.result for r in records],
        passing_ids=verdict.passing,
        flaky_ids=verdict.flaky,
        test_file_hashes=hashes,
        test_count=max(r.result.executed_count for r in records),
        problems=problems,
        warnings=_unique(warnings),
        runner_config=resolved.comparable if resolved is not None else None,
    )


def persist_baseline(store: RunStore, baseline: Baseline, *, lease: Lease) -> None:
    """Store the baseline (one per run) and then each of its test runs. Needs the run's
    driver lease; a second baseline for a run is refused before anything is added."""
    store.put(baseline, lease=lease)
    for result in baseline.runs:
        store.append(result, lease=lease)
