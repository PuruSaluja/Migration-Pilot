"""P2-18 (SPEC §11.2 f, D4): the coverage run, without Docker.

Coverage is measured only with what the repository itself installs, and only for the test
command mpilot detected; anything else is "n/a" (`percent` None) with the reason. The real
tools are exercised on the fixtures in `test_verify_baseline_docker.py`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

import pytest
from test_verify_baseline import (
    GREEN,
    PY_REPO,
    RUN,
    ScriptedSandbox,
    Step,
    detection,
    done,
    overridden,
    reports,
    sandbox_for,
)

from mpilot.models.artifacts import FileBlob
from mpilot.sandbox.base import ExecResult
from mpilot.verify.baseline import run_baseline
from mpilot.verify.coverage import Coverage, measure_coverage
from mpilot.verify.sandbox_io import free_name

PY = ".venv/bin/python"


def pytest_json(percent: float, statements: int = 1000) -> str:
    """coverage.py's report. Its own `percent_covered` includes branches, so it is wrong here on
    purpose: only the lines may count."""
    totals = {
        "covered_lines": percent * statements / 100,
        "num_statements": statements,
        "percent_covered": 1.5,
    }
    return json.dumps({"totals": totals})


def summary_json(pct: Any, total: int = 10) -> str:
    return json.dumps({"total": {"lines": {"pct": pct, "total": total}}})


def writes(name: str, text: str, exit_code: int = 0) -> Step:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.write(name, text)
        return done(exit_code)

    return step


def has(*present: str) -> dict[str, Step]:
    """Probe steps: the probes that name one of `present` succeed, the others fail."""
    probes = {
        "import pytest_cov": "pytest_cov",
        "import coverage": "coverage",
        "@vitest/coverage-v8": "v8",
        "@vitest/coverage-istanbul": "istanbul",
        "test -x node_modules/.bin/c8": "c8",
        "test -x node_modules/.bin/nyc": "nyc",
    }
    return {
        marker: (lambda _, ok=name in present: done(0 if ok else 1))
        for marker, name in probes.items()
    }


def node_repo(script: str, **deps: str) -> dict[str, str]:
    return {
        "package.json": json.dumps(
            {"name": "n", "scripts": {"test": script}, "devDependencies": deps}
        ),
        "package-lock.json": json.dumps({"name": "n", "lockfileVersion": 3, "packages": {}}),
        "test/a.test.js": "",
    }


def measure(
    files: Mapping[str, str], steps: dict[str, Step], command: str | None = None
) -> tuple[Coverage, ScriptedSandbox]:
    tree, env = detection(files) if command is None else overridden(files, command)
    box = sandbox_for(files, steps)
    result = asyncio.run(measure_coverage(box, box.ws, env, tree.paths()))
    return result, box


def ran(box: ScriptedSandbox) -> list[str]:
    return [c for c, _, _ in box.commands if not c.startswith(("rm ", "test ", PY + " -c"))]


# ---------------------------------------------------------------- python


def test_pytest_cov_measures_the_whole_tree() -> None:
    steps = {**has("pytest_cov"), "--cov=.": writes("mpilot-coverage.json", pytest_json(83.333333))}
    result, box = measure(PY_REPO, steps)
    assert result == Coverage(83.33)
    assert ran(box) == [f"{PY} -m pytest -q --cov=. --cov-report=json:mpilot-coverage.json"]
    assert "mpilot-coverage.json" not in box.ws.files


def test_coverage_alone_wraps_the_test_command() -> None:
    steps = {**has("coverage"), "coverage run": writes("mpilot-coverage.json", pytest_json(50.0))}
    result, box = measure(PY_REPO, steps)
    assert result.percent == 50.0
    assert ran(box) == [
        f"{PY} -m coverage run --source=. -m pytest -q; "
        f"{PY} -m coverage json -q -o mpilot-coverage.json"
    ]


def test_unittest_is_measured_with_coverage() -> None:
    files = {
        "requirements.txt": "coverage==7.0\n",
        "tests/__init__.py": "",
        "tests/test_a.py": "import unittest\n\nclass T(unittest.TestCase):\n    pass\n",
    }
    steps = {**has("coverage"), "coverage run": writes("mpilot-coverage.json", pytest_json(75.0))}
    result, box = measure(files, steps)
    assert result.percent == 75.0
    assert ran(box)[0].startswith(f"{PY} -m coverage run --source=. -m unittest discover; ")


def test_without_a_coverage_tool_it_is_not_measurable() -> None:
    result, box = measure(PY_REPO, has())
    assert result.percent is None
    assert "installs no coverage tool" in str(result.note)
    assert ran(box) == []


def test_a_run_that_fails_a_threshold_still_counts() -> None:
    steps = {
        **has("pytest_cov"),
        "--cov=.": writes("mpilot-coverage.json", pytest_json(85.7), exit_code=1),
    }
    result, _ = measure(PY_REPO, steps)
    assert result.percent == 85.7
    assert "exited with 1" in str(result.note)


@pytest.mark.parametrize(
    "report",
    [
        "not json",
        "[]",
        json.dumps({"totals": {}}),
        pytest_json(0.0, statements=0),
        pytest_json(float("nan")),
        pytest_json(101.0),
        json.dumps({"totals": {"covered_lines": "80", "num_statements": 100}}),
        json.dumps({"totals": {"covered_lines": True, "num_statements": 4}}),
        # a number no float holds, and nesting no parser follows
        '{"totals": {"covered_lines": ' + "9" * 400 + ', "num_statements": 1}}',
        "[" * 100_000,
    ],
)
def test_an_unusable_report_is_not_a_measurement(report: str) -> None:
    steps = {**has("pytest_cov"), "--cov=.": writes("mpilot-coverage.json", report)}
    result, box = measure(PY_REPO, steps)
    assert result.percent is None
    assert result.note
    assert "mpilot-coverage.json" not in box.ws.files


def test_no_report_and_a_timeout_are_not_measurements() -> None:
    result, _ = measure(PY_REPO, {**has("pytest_cov"), "--cov=.": lambda _: done(2)})
    assert result.percent is None
    assert "no coverage report" in str(result.note)

    def slow(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-coverage.json", pytest_json(90.0))  # half a run measures nothing
        return done(-1, timed_out=True)

    result, _ = measure(PY_REPO, {**has("pytest_cov"), "--cov=.": slow})
    assert result.percent is None
    assert "timed out" in str(result.note)


def test_a_link_for_a_report_is_refused() -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.ws.files["mpilot-coverage.json"] = FileBlob(
            mode="120000", data=pytest_json(99.0).encode()
        )
        return done()

    result, _ = measure(PY_REPO, {**has("pytest_cov"), "--cov=.": step})
    assert result.percent is None


@pytest.mark.parametrize("command", ["make test", "pytest -x"])
def test_a_command_mpilot_did_not_detect_gets_no_extra_flags(command: str) -> None:
    result, box = measure(PY_REPO, has("pytest_cov"), command=command)
    assert result.percent is None
    assert "not detected" in str(result.note)
    assert box.commands == []


# ---------------------------------------------------------------- node


def test_jest_needs_no_probe() -> None:
    steps = {"--coverage": writes("mpilot-coverage/coverage-summary.json", summary_json(92.5))}
    result, box = measure(node_repo("jest", jest="29"), steps)
    assert result == Coverage(92.5)
    assert ran(box) == [
        "npm test -- --coverage --coverageReporters=json-summary "
        "--coverageDirectory=mpilot-coverage"
    ]
    assert "rm -rf mpilot-coverage" in [c for c, _, _ in box.commands]


@pytest.mark.parametrize(
    ("present", "provider"), [("v8", None), ("istanbul", "--coverage.provider=istanbul")]
)
def test_vitest_uses_the_provider_the_repo_installs(present: str, provider: str | None) -> None:
    steps = {
        **has(present),
        "--coverage.enabled": writes("mpilot-coverage/coverage-summary.json", summary_json(60)),
    }
    result, box = measure(node_repo("vitest run", vitest="3"), steps)
    assert result.percent == 60.0
    (command,) = ran(box)
    assert "--coverage.reporter=json-summary" in command
    assert "--coverage.reportsDirectory=mpilot-coverage" in command
    assert (provider or "--coverage.provider") in command if provider else "provider" not in command


@pytest.mark.parametrize("tool", ["c8", "nyc"])
def test_mocha_is_wrapped_in_the_tool_the_repo_installs(tool: str) -> None:
    steps = {
        **has(tool),
        f"node_modules/.bin/{tool} --": writes(
            "mpilot-coverage/coverage-summary.json", summary_json(70)
        ),
    }
    result, box = measure(node_repo("mocha", mocha="11"), steps)
    assert result.percent == 70.0
    (command,) = ran(box)
    assert command.startswith(f"node_modules/.bin/{tool} --all --reporter=json-summary ")
    assert command.endswith(" npm test")


@pytest.mark.parametrize("script", ["vitest run", "mocha"])
def test_a_node_runner_without_its_coverage_tool_is_not_measurable(script: str) -> None:
    result, _ = measure(node_repo(script), has())
    assert result.percent is None
    assert "installs no coverage tool" in str(result.note)


def test_a_wrapped_test_script_gets_no_flags() -> None:
    result, box = measure(node_repo("tsc && jest", jest="29"), {})
    assert result.percent is None
    assert box.commands == []


@pytest.mark.parametrize("report", [summary_json("Unknown"), summary_json(100, total=0)])
def test_a_summary_with_nothing_measured_is_not_a_measurement(report: str) -> None:
    steps = {"--coverage": writes("mpilot-coverage/coverage-summary.json", report)}
    result, _ = measure(node_repo("jest", jest="29"), steps)
    assert result.percent is None


# ---------------------------------------------------------------- the files around it


def test_a_tracked_file_is_never_removed() -> None:
    files = {**PY_REPO, ".coverage": "committed by mistake", "mpilot-coverage.json": "mine"}

    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-coverage-1.json", pytest_json(40.0))
        return done()

    result, box = measure(files, {**has("pytest_cov"), "--cov=.": step})
    assert result.percent == 40.0
    assert box.ws.files["mpilot-coverage.json"].data == b"mine"
    removed = " ".join(c for c, _, _ in box.commands if c.startswith("rm "))
    assert ".coverage" not in removed.split()


@pytest.mark.parametrize(
    ("name", "paths", "expected"),
    [
        ("a.json", set(), "a.json"),
        ("a.json", {"a.json"}, "a-1.json"),
        ("mpilot-coverage", {"mpilot-coverage/x"}, "mpilot-coverage-1"),
        ("mpilot-coverage", {"mpilot-coverage", "mpilot-coverage-1"}, "mpilot-coverage-2"),
    ],
)
def test_free_names_work_with_and_without_a_suffix(
    name: str, paths: set[str], expected: str
) -> None:
    assert free_name(name, frozenset(paths)) == expected


# ---------------------------------------------------------------- in the baseline


def baseline(files: Mapping[str, str], steps: dict[str, Step]) -> tuple[Any, ScriptedSandbox]:
    tree, env = detection(files)
    box = sandbox_for(files, steps)
    return asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN)), box


def test_coverage_is_one_extra_run_after_the_three_that_are_judged() -> None:
    steps = {
        **has("pytest_cov"),
        "--cov=.": writes("mpilot-coverage.json", pytest_json(88.0)),
        "--junitxml": reports(GREEN, GREEN, GREEN),
    }
    b, box = baseline(PY_REPO, steps)
    assert b.coverage_pct == 88.0
    assert len(b.runs) == 3
    commands = [c for c, _, _ in box.commands if "pytest -q" in c]
    assert [("--cov" in c) for c in commands] == [False, False, False, True]
    assert b.warnings == []


def test_not_measurable_is_recorded_and_is_no_problem() -> None:
    b, _ = baseline(PY_REPO, {**has(), "--junitxml": reports(GREEN, GREEN, GREEN)})
    assert b.coverage_pct is None
    assert b.problems == []
    assert any(w.startswith("coverage not measured") for w in b.warnings)


def test_a_baseline_that_cannot_be_used_is_not_measured() -> None:
    bad = (("test_x",), ("test_y",))
    b, box = baseline(PY_REPO, {**has("pytest_cov"), "--junitxml": reports(bad, bad, bad)})
    assert b.problems
    assert b.coverage_pct is None
    assert not any("--cov" in c or "import" in c for c, _, _ in box.commands)


def test_a_note_from_a_measured_run_is_kept() -> None:
    steps = {
        **has("pytest_cov"),
        "--cov=.": writes("mpilot-coverage.json", pytest_json(10.0), exit_code=1),
        "--junitxml": reports(GREEN, GREEN, GREEN),
    }
    b, _ = baseline(PY_REPO, steps)
    assert b.coverage_pct == 10.0
    assert b.problems == []
    assert any("coverage run exited with 1" in w for w in b.warnings)


def test_a_report_left_from_before_is_never_read() -> None:
    tree, env = detection(PY_REPO)
    box = sandbox_for(PY_REPO, {**has("pytest_cov"), "--cov=.": lambda _: done(2)})
    box.write("mpilot-coverage.json", pytest_json(99.0))
    result = asyncio.run(measure_coverage(box, box.ws, env, tree.paths()))
    assert result.percent is None


@pytest.mark.parametrize(
    ("files", "marker", "made"),
    [
        (PY_REPO, "--cov=.", (".coverage", "mpilot-coverage.json")),
        (
            node_repo("mocha", c8="10"),
            "node_modules/.bin/c8 --",
            (".nyc_output/a", "mpilot-coverage/raw/a"),
        ),
    ],
)
def test_nothing_the_coverage_tool_made_is_left(
    files: Mapping[str, str], marker: str, made: tuple[str, ...]
) -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        for name in made:
            box.write(name, "data")
        return done(1)

    steps = {**has("pytest_cov", "c8"), marker: step}
    _, box = measure(files, steps)
    assert set(box.ws.files) == set(files)
