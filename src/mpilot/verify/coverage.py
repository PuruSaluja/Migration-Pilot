"""The coverage run (SPEC §11.2 (f), D4): one extra test run that measures line coverage.

Only what the repository itself installs is used, and only for the test command mpilot
detected, whose shape is known (an override, a CI step or a wrapped script gets no extra
flags). Everything else is not measurable: `Coverage.percent` is None and `note` says why.

- pytest: `pytest-cov` (`--cov=.`), else `coverage run`; unittest: `coverage run`. The source
  is the whole tree (`.`), so a file no test imports counts as uncovered: without that,
  losing a test could raise the percentage.
- jest: its built-in coverage. vitest: the installed `@vitest/coverage-v8` or `-istanbul`.
  mocha: the installed `c8` or `nyc`.

The baseline and the final run (P3-13) must measure the same way: both use
`measure_coverage` on the same detection. The exit code does not matter when a report was
written (a threshold fails the run after measuring it); a run that timed out measures nothing.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final

from mpilot.detect.env import EnvDetection
from mpilot.detect.node import NodeDetection
from mpilot.detect.python import VENV_PYTHON, PythonDetection
from mpilot.sandbox.base import Sandbox, Workspace
from mpilot.verify.sandbox_io import UnreadableError, free_name, sh, take

COVERAGE_FILE: Final = "mpilot-coverage.json"
COVERAGE_DIR: Final = "mpilot-coverage"
_SUMMARY: Final = "coverage-summary.json"
_MAX_REPORT_BYTES: Final = 16 * 1024 * 1024
_ENV: Final = {"CI": "true"}


@dataclass(frozen=True)
class Coverage:
    percent: float | None  # None: not measurable
    note: str | None = None


@dataclass(frozen=True)
class _Plan:
    command: str
    report: str  # the workspace file the percentage is read from
    probe: str | None = None  # exits 0 only if the tool is installed; None: built in
    folder: str | None = None  # removed with the report
    litter: tuple[str, ...] = ()  # the tool's own data files, removed if the repo has none


def _python_plans(detection: PythonDetection, paths: frozenset[str]) -> Iterator[_Plan]:
    runner, command = detection.test_runner, detection.test_cmd
    if runner is None or command is None:  # pragma: no cover - a detected command has both
        return
    report = free_name(COVERAGE_FILE, paths)
    litter = (".coverage",)
    if runner.value == "pytest":
        yield _Plan(
            f"{command.value} --cov=. --cov-report=json:{report}",
            report,
            probe=f"{VENV_PYTHON} -c 'import pytest_cov'",
            litter=litter,
        )
    module = "pytest -q" if runner.value == "pytest" else "unittest discover"
    yield _Plan(
        f"{VENV_PYTHON} -m coverage run --source=. -m {module}; "
        f"{VENV_PYTHON} -m coverage json -q -o {report}",
        report,
        probe=f"{VENV_PYTHON} -c 'import coverage'",
        litter=litter,
    )


def _node_plans(detection: NodeDetection, paths: frozenset[str]) -> Iterator[_Plan]:
    runner, command = detection.args_runner, detection.test_cmd
    if runner is None or command is None:
        return
    folder = free_name(COVERAGE_DIR, paths)
    report = f"{folder}/{_SUMMARY}"
    separator = " -- " if detection.package_manager.value == "npm" else " "
    base = f"{command.value}{separator}"
    if runner == "jest":
        flags = f"--coverage --coverageReporters=json-summary --coverageDirectory={folder}"
        yield _Plan(base + flags, report, folder=folder)
    elif runner == "vitest":
        flags = (
            "--coverage.enabled --coverage.reporter=json-summary "
            f"--coverage.reportsDirectory={folder}"
        )
        for provider, extra in (("v8", ""), ("istanbul", " --coverage.provider=istanbul")):
            yield _Plan(
                base + flags + extra,
                report,
                probe=f"test -d node_modules/@vitest/coverage-{provider}",
                folder=folder,
            )
    elif runner == "mocha":  # pragma: no branch - args_runner is one of the three
        for tool, temp in (("c8", "--temp-directory"), ("nyc", "--temp-dir")):
            yield _Plan(
                f"node_modules/.bin/{tool} --all --reporter=json-summary "
                f"--report-dir={folder} {temp}={folder}/raw {command.value}",
                report,
                probe=f"test -x node_modules/.bin/{tool}",
                folder=folder,
                litter=(".nyc_output",),
            )


def _plans(detection: EnvDetection, paths: frozenset[str]) -> Iterator[_Plan]:
    if detection.node is not None:
        yield from _node_plans(detection.node, paths)
    elif detection.python is not None:  # pragma: no branch - Java is Phase 10
        yield from _python_plans(detection.python, paths)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _percent(text: str, folder: str | None) -> float | None:
    """The line coverage in a coverage.py JSON report, or in a `json-summary` one (`folder`
    set), or None when the report measured nothing or cannot be read. coverage.py's own
    `percent_covered` mixes branches in when the repository measures them, so it is not used."""
    try:
        data = json.loads(text)
        if folder is None:
            totals = data["totals"]
            covered, count = _number(totals["covered_lines"]), _number(totals["num_statements"])
            value = 100 * covered / count if covered is not None and count else None
        else:
            lines = data["total"]["lines"]
            value, count = _number(lines["pct"]), _number(lines["total"])
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        return None
    if value is None or count is None or count <= 0:
        return None
    if not math.isfinite(value) or not 0 <= value <= 100:
        return None
    return round(value, 2)


async def _clean(sb: Sandbox, plan: _Plan, paths: frozenset[str]) -> None:
    if plan.folder is not None:
        await sh(sb, f"rm -rf {plan.folder}")
    else:
        await sh(sb, f"rm -rf {plan.report}")
    for name in plan.litter:
        if name not in paths and not any(p.startswith(name + "/") for p in paths):
            await sh(sb, f"rm -rf {name}")


async def measure_coverage(
    sb: Sandbox, ws: Workspace, detection: EnvDetection, paths: frozenset[str]
) -> Coverage:
    """Run the tests once with coverage. `paths` are the repository's files (nothing of
    theirs is overwritten or removed)."""
    if detection.profile.test_cmd != detection.heuristic_test_cmd:
        return Coverage(None, "the test command was not detected by mpilot (override or CI)")
    plans = list(_plans(detection, paths))
    if not plans:
        return Coverage(None, "the test command cannot take coverage flags")
    for plan in plans:
        if plan.probe is not None and (await sh(sb, plan.probe)).exit_code != 0:
            continue
        await _clean(sb, plan, paths)
        result = await sh(sb, plan.command, env=dict(_ENV))
        try:
            text = await take(sb, ws, plan.report, _MAX_REPORT_BYTES)
        except UnreadableError as exc:
            return Coverage(None, f"the coverage report cannot be read: {exc}")
        finally:
            await _clean(sb, plan, paths)
        if result.timed_out or result.killed_disk_limit:
            return Coverage(None, "the coverage run timed out or filled the disk")
        if text is None:
            return Coverage(None, f"the run wrote no coverage report (exit {result.exit_code})")
        percent = _percent(text, plan.folder)
        if percent is None:
            return Coverage(None, "the coverage report measured nothing that can be read")
        note = f"the coverage run exited with {result.exit_code}" if result.exit_code else None
        return Coverage(percent, note)
    return Coverage(None, "the repository installs no coverage tool for its test runner")
