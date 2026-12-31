"""P2-17 (SPEC FR-4, §11.2, §9.5): the baseline, without Docker.

The judging rules are pure (`judge`). The pipeline runs against a scripted sandbox that
answers each command and writes the files a real run would leave in the workspace. The real
sandbox is in `test_verify_baseline_docker.py`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pytest

from mpilot.core.types import RunId, RunStatus
from mpilot.detect.env import EnvDetection, detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.models.domain import BaselineStop, TestResult, TestStage, VerifyStage
from mpilot.sandbox.base import ExecResult
from mpilot.testing.doubles import DictTree
from mpilot.testing.infra_doubles import FakeSandbox, MemoryWorkspace
from mpilot.verify.baseline import RunRecord, judge, run_baseline

RUN = RunId("run-baseline")
COMMIT = "a" * 40


# ---------------------------------------------------------------- the judging rules


def record(
    passed: tuple[str, ...] = (),
    failed: tuple[str, ...] = (),
    *,
    exit_code: int | None = None,
    skipped: int = 0,
    ids_known: bool = True,
    unreadable: str | None = None,
    timed_out: bool = False,
) -> RunRecord:
    result = TestResult(
        run_id=RUN,
        stage=TestStage.BASELINE,
        passed=len(passed),
        failed=len(failed),
        skipped=skipped,
        errors=0,
        passed_ids=frozenset(passed) if ids_known else frozenset(),
        failed_ids=frozenset(failed),
        duration_s=1.0,
    )
    code = (1 if failed else 0) if exit_code is None else exit_code
    return RunRecord(
        result=result,
        exit_code=code,
        ids_known=ids_known,
        unreadable=unreadable,
        timed_out=timed_out,
    )


def kinds(verdict: Any) -> list[BaselineStop]:
    return [p.kind for p in verdict.problems]


def test_a_green_baseline_has_every_test_in_p0() -> None:
    verdict = judge([record(("a", "b"))] * 3)
    assert verdict.passing == {"a", "b"}
    assert verdict.flaky == frozenset()
    assert verdict.problems == []


def test_a_test_failing_every_run_is_red() -> None:
    verdict = judge([record(("a",), ("b",))] * 3)
    assert kinds(verdict) == [BaselineStop.TESTS_RED]
    assert "b" in verdict.problems[0].message
    assert verdict.passing == {"a"}


def mixed(total: int, flaky: int) -> list[RunRecord]:
    stable = tuple(f"t{i}" for i in range(total - flaky))
    shaky = tuple(f"f{i}" for i in range(flaky))
    return [record(stable + shaky), record(stable, shaky), record(stable + shaky)]


def test_a_test_with_mixed_results_is_flaky_and_left_out_of_p0() -> None:
    verdict = judge(mixed(40, 1))
    assert verdict.flaky == {"f0"}
    assert "f0" not in verdict.passing
    assert len(verdict.passing) == 39
    assert verdict.problems == []  # 2.5%: reported, the run goes on


@pytest.mark.parametrize(("flaky", "red"), [(1, False), (2, True)])
def test_more_than_five_percent_flaky_is_red(flaky: int, red: bool) -> None:
    verdict = judge(mixed(20, flaky))  # 1 of 20 is exactly 5%: not "more than"
    assert (BaselineStop.TOO_FLAKY in kinds(verdict)) is red


def test_the_flaky_limit_is_configurable() -> None:
    assert kinds(judge(mixed(20, 1), max_flaky_pct=4.0)) == [BaselineStop.TOO_FLAKY]


def test_passed_in_one_run_and_skipped_or_missing_in_another_is_flaky() -> None:
    runs = [record(("a", *[f"s{i}" for i in range(30)]))]
    runs += [record(tuple(f"s{i}" for i in range(30)), skipped=1)] * 2
    verdict = judge(runs)
    assert verdict.flaky == {"a"}
    assert "a" not in verdict.passing


def test_failing_every_time_it_ran_is_flaky_if_it_did_not_always_run() -> None:
    others = tuple(f"s{i}" for i in range(30))
    verdict = judge([record(others, ("x",)), record(others), record(others, ("x",))])
    assert verdict.flaky == {"x"}
    assert verdict.problems == []


def test_a_nonzero_exit_that_names_no_failing_test_is_red() -> None:
    """A coverage threshold or a crash after the tests: the baseline is not green."""
    verdict = judge([record(("a",), exit_code=1)] * 3)
    assert kinds(verdict) == [BaselineStop.TESTS_RED]


def test_failures_with_exit_zero_do_not_pass_as_green() -> None:
    verdict = judge([record(("a",), ("b",), exit_code=0), record(("a", "b")), record(("a", "b"))])
    assert kinds(verdict) == [BaselineStop.TESTS_RED]


def test_a_timeout_is_red() -> None:
    verdict = judge([record(("a",), exit_code=-1, timed_out=True)])
    assert kinds(verdict) == [BaselineStop.TESTS_RED]
    assert "timed out" in verdict.problems[0].message


def test_no_executed_test_is_not_a_baseline() -> None:
    verdict = judge([record(skipped=3)] * 3)
    assert kinds(verdict) == [BaselineStop.NO_TESTS]


def test_a_run_that_left_no_readable_result_stops() -> None:
    verdict = judge([record(("a",)), record(unreadable="no summary"), record(("a",))])
    assert kinds(verdict) == [BaselineStop.NO_RESULTS]
    assert verdict.passing == frozenset()


def test_unknown_passed_ids_never_become_p0() -> None:
    verdict = judge([record(("a",), ids_known=False)] * 3)
    assert kinds(verdict) == [BaselineStop.PASSED_IDS_UNKNOWN]
    assert verdict.passing == frozenset()
    assert verdict.flaky == frozenset()
    assert "verbose" in verdict.problems[0].message


def test_a_failure_with_unknown_passed_ids_is_red_not_flaky() -> None:
    runs = [record(("a",), ids_known=False), record((), ("x",), ids_known=False)]
    verdict = judge([*runs, runs[0]])
    assert kinds(verdict) == [BaselineStop.TESTS_RED]
    assert verdict.flaky == frozenset()


# ---------------------------------------------------------------- the pipeline


def junit_xml(passed: tuple[str, ...] = (), failed: tuple[str, ...] = ()) -> str:
    cases = "".join(f'<testcase classname="tests.test_a" name="{n}"/>' for n in passed)
    cases += "".join(
        f'<testcase classname="tests.test_a" name="{n}"><failure message="boom"/></testcase>'
        for n in failed
    )
    return f'<testsuites><testsuite name="pytest">{cases}</testsuite></testsuites>'


def done(exit_code: int = 0, stdout: str = "", **extra: Any) -> ExecResult:
    return ExecResult(
        exit_code=exit_code,
        stdout_tail=stdout,
        stderr_tail="",
        duration_s=0.5,
        truncated=False,
        **extra,
    )


Step = Callable[["ScriptedSandbox"], ExecResult]


@dataclass
class ScriptedSandbox(FakeSandbox):
    """Answers `sh -c` commands: `steps` maps a substring of the command to its effect."""

    ws: MemoryWorkspace = field(default_factory=MemoryWorkspace)
    steps: dict[str, Step] = field(default_factory=dict)
    commands: list[tuple[str, dict[str, str]]] = field(default_factory=list)

    async def exec(
        self,
        argv: Any,
        *,
        timeout_s: int,
        cwd: str = "/workspace",
        env: Mapping[str, str] | None = None,
    ) -> ExecResult:
        assert not self.is_frozen
        assert list(argv[:2]) == ["sh", "-c"]
        command = argv[2]
        self.commands.append((command, dict(env or {})))
        if command.startswith(("rm -f ", "rm -rf ")):
            for name in command.split()[2:]:  # the fake of `rm`: a file, or a whole folder
                for path in [p for p in self.ws.files if p == name or p.startswith(name + "/")]:
                    del self.ws.files[path]
            return done()
        for marker, step in self.steps.items():
            if marker in command:
                return step(self)
        return done()

    def write(self, name: str, text: str) -> None:
        self.ws.files[name] = FileBlob(mode="100644", data=text.encode())


PY_REPO = {
    "requirements.txt": "pytest==8.4.2\n",
    "tests/__init__.py": "",
    "tests/test_a.py": "def test_x():\n    pass\n",
    "app.py": "x = 1\n",
}


def detection(files: Mapping[str, str]) -> tuple[DictTree, EnvDetection]:
    tree = DictTree(COMMIT, dict(files))
    return tree, detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")


def sandbox_for(files: Mapping[str, str], steps: dict[str, Step]) -> ScriptedSandbox:
    ws = MemoryWorkspace({p: FileBlob(mode="100644", data=t.encode()) for p, t in files.items()})
    box = ScriptedSandbox(ws=ws, steps=steps)
    ws.sandbox = box
    return box


def reports(*runs: tuple[tuple[str, ...], tuple[str, ...]]) -> Step:
    """One JUnit report per test run, in order."""
    queue = list(runs)

    def step(box: ScriptedSandbox) -> ExecResult:
        passed, failed = queue.pop(0)
        box.write("mpilot-junit.xml", junit_xml(passed, failed))
        return done(1 if failed else 0)

    return step


def baseline_of(
    files: Mapping[str, str], steps: dict[str, Step], **kwargs: Any
) -> tuple[Any, ScriptedSandbox]:
    tree, env = detection(files)
    box = sandbox_for(files, steps)
    result = asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN, **kwargs))
    return result, box


GREEN = (("test_x", "test_y"), ())


def test_a_green_repo_records_p0_the_count_and_the_test_file_hashes() -> None:
    b, _ = baseline_of(PY_REPO, {"--junitxml": reports(GREEN, GREEN, GREEN)})
    assert b.problems == []
    assert b.end_status() is None
    assert b.passing_ids == {"tests.test_a::test_x", "tests.test_a::test_y"}
    assert b.test_count == 2
    assert len(b.runs) == 3
    assert b.test_file_hashes == {
        p: hashlib.sha256(PY_REPO[p].encode()).hexdigest()
        for p in ("tests/__init__.py", "tests/test_a.py")
    }
    assert [s.stage for s in b.stages] == [VerifyStage.INSTALL]


def test_packages_are_fetched_and_installed_once_and_tests_run_three_times() -> None:
    _, box = baseline_of(PY_REPO, {"--junitxml": reports(GREEN, GREEN, GREEN)})
    assert len([c for c, _ in box.commands if "pip install" in c]) == 1
    assert len(box.fetches) == 1
    test_runs = [(c, e) for c, e in box.commands if "--junitxml" in c]
    assert len(test_runs) == 3
    assert all(e["CI"] == "true" for _, e in test_runs)


def test_no_report_is_left_behind_and_the_repo_is_not_edited() -> None:
    _, box = baseline_of(PY_REPO, {"--junitxml": reports(GREEN, GREEN, GREEN)})
    assert {p: b.data.decode() for p, b in box.ws.files.items()} == PY_REPO


def test_a_report_name_the_repo_already_uses_is_not_touched() -> None:
    files = {**PY_REPO, "mpilot-junit.xml": "<mine/>"}

    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-junit-1.xml", junit_xml(("test_x",)))
        return done()

    b, box = baseline_of(files, {"--junitxml": step})
    assert b.problems == []
    assert box.ws.files["mpilot-junit.xml"].data == b"<mine/>"
    assert not any("mpilot-junit.xml" in c for c, _ in box.commands)


def test_a_failed_install_is_a_stored_red_baseline_with_no_test_runs() -> None:
    b, box = baseline_of(PY_REPO, {"pip install": lambda _: done(1, "no such package")})
    assert b.red_stage is VerifyStage.INSTALL
    assert b.end_status() is RunStatus.END_BASELINE_RED
    assert (b.runs, b.passing_ids, b.test_count, b.test_file_hashes) == ([], frozenset(), 0, {})
    assert "no such package" in b.stages[0].log_tail
    assert len(box.commands) == 1


@pytest.mark.parametrize("stage", [VerifyStage.BUILD, VerifyStage.TYPECHECK])
def test_a_red_build_or_typecheck_stops_before_the_tests(stage: VerifyStage) -> None:
    marker = "npm run build" if stage is VerifyStage.BUILD else "npm run typecheck"
    b, box = baseline_of(NODE_REPO, {marker: lambda _: done(2, "TS1005")})
    assert b.red_stage is stage
    assert b.end_status() is RunStatus.END_BASELINE_RED
    assert b.runs == []
    assert not any("jest" in c and "reporters" in c for c, _ in box.commands)


def test_a_red_test_ends_the_baseline_red() -> None:
    bad = (("test_x",), ("test_y",))
    b, _ = baseline_of(PY_REPO, {"--junitxml": reports(bad, bad, bad)})
    assert b.end_status() is RunStatus.END_BASELINE_RED
    assert b.passing_ids == {"tests.test_a::test_x"}


def test_a_flaky_test_is_recorded() -> None:
    names = tuple(f"test_{i}" for i in range(30))
    ok, bad = (names, ()), (names[:-1], names[-1:])
    b, _ = baseline_of(PY_REPO, {"--junitxml": reports(ok, bad, ok)})
    assert b.flaky_ids == {"tests.test_a::test_29"}
    assert b.end_status() is None
    assert len(b.passing_ids) == 29


def test_without_a_report_or_a_log_summary_there_is_no_result() -> None:
    b, _ = baseline_of(PY_REPO, {"--junitxml": lambda _: done(1, "Segmentation fault")})
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]
    assert b.end_status() is RunStatus.END_BASELINE_RED


def test_a_timed_out_suite_is_not_run_again() -> None:
    b, box = baseline_of(PY_REPO, {"--junitxml": lambda _: done(-1, "", timed_out=True)})
    assert b.end_status() is RunStatus.END_BASELINE_RED
    assert len([c for c, _ in box.commands if "--junitxml" in c]) == 1


def test_a_report_the_run_did_not_write_is_never_read() -> None:
    """A stale or planted report is removed before the run."""
    files = dict(PY_REPO)
    tree, env = detection(files)
    box = sandbox_for(files, {"--junitxml": lambda _: done(1, "crash")})
    box.write("mpilot-junit.xml", junit_xml(("test_x",)))
    b = asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN))
    assert b.runs[0].passed == 0
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]


def test_a_report_that_is_a_link_is_refused() -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        report = junit_xml(("test_x",)).encode()  # would parse, if a link were followed
        box.ws.files["mpilot-junit.xml"] = FileBlob(mode="120000", data=report)
        return done()

    b, _ = baseline_of(PY_REPO, {"--junitxml": step})
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]


# ---------------------------------------------------------------- the log fallback


def overridden(files: Mapping[str, str], command: str) -> tuple[DictTree, EnvDetection]:
    from mpilot.knowledge.base import DetectOverrides

    tree = DictTree(COMMIT, dict(files))
    env = detect_env(
        tree,
        image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}",
        user=DetectOverrides(test_cmd=command),
    )
    return tree, env


def logs(text: str, exit_code: int = 0) -> Step:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-test.log", text)
        return done(exit_code)

    return step


VERBOSE = "tests/test_a.py::test_x PASSED [100%]\n\n===== 1 passed in 0.01s =====\n"
QUIET = ".\n1 passed in 0.01s\n"


@pytest.mark.parametrize(("text", "stops"), [(VERBOSE, []), (QUIET, ["passed_ids_unknown"])])
def test_an_overridden_command_is_read_from_its_whole_output(text: str, stops: list[str]) -> None:
    command = "make test && make more"
    tree, env = overridden(PY_REPO, command)
    box = sandbox_for(PY_REPO, {"make test": logs(text)})
    b = asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN))
    assert [p.kind.value for p in b.problems] == stops
    ran = next(c for c, _ in box.commands if "make test" in c)
    assert ran == "{\nmake test && make more\n} > mpilot-test.log 2>&1"
    assert "mpilot-test.log" not in box.ws.files
    assert b.end_status() is (RunStatus.END_ESCALATED if stops else None)


# ---------------------------------------------------------------- the classifier and jest's config


NODE_REPO = {
    "package.json": json.dumps(
        {
            "name": "n",
            "scripts": {"test": "jest", "build": "node b.js", "typecheck": "tsc --noEmit"},
            "devDependencies": {"jest": "29.7.0", "jest-junit": "16.0.0"},
        }
    ),
    "package-lock.json": json.dumps({"name": "n", "lockfileVersion": 3, "packages": {}}),
    "test/a.test.js": "test('a', () => {});\n",
    "setup/env.js": "",
}

JEST_XML = (
    '<testsuites><testsuite name="s"><testcase classname="test/a.test.js" name=" › a" '
    'file="test/a.test.js"/></testsuite></testsuites>'
)


def jest_report(box: ScriptedSandbox) -> ExecResult:
    box.write("mpilot-junit.xml", JEST_XML)
    return done()


def show_config(document: Any) -> Step:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-show-config.json", "> jest --showConfig\n" + json.dumps(document))
        return done()

    return step


RESOLVED = {
    "configs": [{"rootDir": "/workspace", "setupFiles": ["/workspace/setup/env.js"]}],
    "globalConfig": {"rootDir": "/workspace"},
    "version": "29.7.0",
}


def test_jests_resolved_config_names_setup_files_and_is_kept() -> None:
    steps = {"--showConfig": show_config(RESOLVED), "jest-junit": jest_report}
    b, box = baseline_of(NODE_REPO, steps)
    assert b.problems == []
    assert "setup/env.js" in b.test_file_hashes  # no pattern matches it: jest named it
    assert b.runner_config is not None
    assert "setup/env.js" in b.runner_config
    commands = [c for c, _ in box.commands]
    install = next(i for i, c in enumerate(commands) if "npm ci" in c)
    asked = next(i for i, c in enumerate(commands) if "--showConfig" in c)
    build = next(i for i, c in enumerate(commands) if "npm run build" in c)
    assert install < asked < build  # before repo code of the other stages runs
    assert "mpilot-show-config.json" not in box.ws.files


def test_an_unusable_resolved_config_leaves_the_static_reading_and_says_so() -> None:
    steps = {"--showConfig": lambda _: done(1), "jest-junit": jest_report}
    b, _ = baseline_of(NODE_REPO, steps)
    assert b.problems == []
    assert b.runner_config is None
    assert any("showConfig" in w for w in b.warnings)


def test_a_blocking_classifier_finding_ends_the_baseline_for_the_owner() -> None:
    files = {**NODE_REPO, "jest.config.js": "module.exports = { setupFiles: getSetup() };"}
    b, _ = baseline_of(files, {"--showConfig": lambda _: done(1), "jest-junit": jest_report})
    assert [p.kind for p in b.problems] == [BaselineStop.CLASSIFIER_BLOCKING]
    assert "jest.config.js" in b.problems[0].message
    assert b.end_status() is RunStatus.END_ESCALATED


def test_a_test_run_that_changes_a_test_file_is_reported() -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("tests/test_a.py", "def test_x():\n    assert False\n")
        box.write("mpilot-junit.xml", junit_xml(("test_x",)))
        return done()

    b, _ = baseline_of(PY_REPO, {"--junitxml": step})
    assert any("tests/test_a.py" in w for w in b.warnings)
    # the hashes are of the repository as it was checked out, before anything ran
    assert (
        b.test_file_hashes["tests/test_a.py"]
        == hashlib.sha256(PY_REPO["tests/test_a.py"].encode()).hexdigest()
    )


def test_a_command_stopped_at_the_disk_limit_has_no_result() -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-junit.xml", junit_xml(("test_x",)))  # half a run is no result
        return done(-1, killed_disk_limit=True)

    b, _ = baseline_of(PY_REPO, {"--junitxml": step})
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]
    assert "disk limit" in b.problems[0].message


def test_duplicate_test_ids_are_warned_about() -> None:
    twice = (("test_x", "test_x"), ())
    b, _ = baseline_of(PY_REPO, {"--junitxml": reports(twice, twice, twice)})
    assert any("more than once" in w and "test_x" in w for w in b.warnings)


def test_a_workspace_the_tests_leave_unreadable_is_warned_about_not_raised() -> None:
    from mpilot.core.errors import PathEscapeError

    class Poisoned(MemoryWorkspace):
        walks = 0

        def walk_tree(self, rules: Any) -> Any:
            self.walks += 1
            if self.walks > 1:
                raise PathEscapeError("a FIFO in the workspace")
            return super().walk_tree(rules)

    tree, env = detection(PY_REPO)
    box = sandbox_for(PY_REPO, {"--junitxml": reports(GREEN, GREEN, GREEN)})
    ws = Poisoned(box.ws.files, box)
    box.ws = ws
    b = asyncio.run(run_baseline(box, ws, env, tree, run_id=RUN))
    assert any("could not be read again" in w for w in b.warnings)
    assert b.problems == []


def test_a_report_the_repo_holds_as_a_folder_is_avoided_too() -> None:
    files = {**PY_REPO, "mpilot-junit.xml/keep": ""}

    def step(box: ScriptedSandbox) -> ExecResult:
        box.write("mpilot-junit-1.xml", junit_xml(("test_x",)))
        return done()

    b, _ = baseline_of(files, {"--junitxml": step})
    assert b.problems == []


def test_an_overridden_command_with_no_summary_has_no_result() -> None:
    tree, env = overridden(PY_REPO, "make test")
    box = sandbox_for(PY_REPO, {"make test": logs("make: nothing to be done\n")})
    b = asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN))
    assert [p.kind for p in b.problems] == [BaselineStop.NO_RESULTS]


def test_nothing_else_runs_after_a_failed_install() -> None:
    b, box = baseline_of(NODE_REPO, {"npm ci": lambda _: done(1, "ERESOLVE")})
    assert b.red_stage is VerifyStage.INSTALL
    assert [c.rpartition("; ")[2] for c, _ in box.commands if not c.startswith("head ")] == [
        "npm ci"
    ]


def test_what_we_say_about_an_install_is_a_warning() -> None:
    """Also if the install hid its failure: nothing else would show it. What scripts print is not
    ours, however it looks."""
    asked = '{"name": "tool", "version": "1", "method": "GET", "url": "https://x.example/y"}'
    answer = done().model_copy(update={"stdout_tail": asked})
    forged = "".join(f"[mpilot] fake {n}\n" for n in range(300))
    printed = done().model_copy(update={"stderr_tail": forged})
    b, _ = baseline_of(NODE_REPO, {"head -c": lambda _: answer, "npm ci": lambda _: printed})
    assert any(w.startswith("tool@1 wants to download while it installs") for w in b.warnings)
    assert not any("fake" in w for w in b.warnings)


def test_the_packages_that_may_download_reach_the_install() -> None:
    url = "https://github.com/o/r/releases/download/v1/x"
    asked = json.dumps({"name": "tool", "version": "1", "method": "GET", "url": url})
    answer = done().model_copy(update={"stdout_tail": asked})
    steps = {"head -c": lambda _: answer}
    _, box = baseline_of(NODE_REPO, steps, allow_downloads=frozenset({"tool"}))
    assert len(box.fetches) == 2


def test_the_test_count_is_the_highest_of_the_runs() -> None:
    three = (("test_x", "test_y", "test_z"), ())
    b, _ = baseline_of(PY_REPO, {"--junitxml": reports(GREEN, three, GREEN)})
    assert b.test_count == 3
    assert b.flaky_ids == {"tests.test_a::test_z"}


def test_passed_ids_from_a_truncated_tail_are_not_trusted() -> None:
    def step(box: ScriptedSandbox) -> ExecResult:
        return ExecResult(
            exit_code=0,
            stdout_tail=VERBOSE,
            stderr_tail="",
            duration_s=1.0,
            truncated=True,  # no report, and only the end of the output was kept
        )

    b, _ = baseline_of(PY_REPO, {"--junitxml": step})
    assert [p.kind for p in b.problems] == [BaselineStop.PASSED_IDS_UNKNOWN]
    assert b.passing_ids == frozenset()


def test_an_overridden_command_may_run_another_runner_than_detected() -> None:
    """pytest was detected; the command the owner gave runs unittest."""
    output = "test_x (tests.test_a.T.test_x) ... ok\n\nRan 1 test in 0.001s\n\nOK\n"
    tree, env = overridden(PY_REPO, "make unit")
    box = sandbox_for(PY_REPO, {"make unit": logs(output)})
    b = asyncio.run(run_baseline(box, box.ws, env, tree, run_id=RUN))
    assert b.problems == []
    assert b.passing_ids == {"tests.test_a.T.test_x"}


def test_a_red_stage_is_red_even_with_no_problem_recorded() -> None:
    from mpilot.models.domain import Baseline, VerifyStageResult

    stored = Baseline(
        run_id=RUN,
        stages=[VerifyStageResult(stage=VerifyStage.INSTALL, passed=False)],
        passing_ids=frozenset(),
        flaky_ids=frozenset(),
        test_file_hashes={},
        test_count=0,
    )
    assert stored.end_status() is RunStatus.END_BASELINE_RED
