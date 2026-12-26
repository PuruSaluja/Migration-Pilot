"""P2-17 (SPEC FR-4, §11.2): the baseline on the offline fixtures in the real sandbox.

py-red and node-red end BASELINE_RED; py-flaky reports its flaky test and goes on, and with a
second one (over 5%) ends BASELINE_RED; the green ones record P0. In every case the
repository's own files are unchanged afterwards. Needs `scripts/fetch-fixture-deps.py`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path

import docker
import pytest
from docker_helpers import Runner, client, make_spec, run, run_id  # noqa: F401
from fixture_repos import FIXTURES, materialize

from mpilot.config import SandboxSettings
from mpilot.core.types import RunId, RunStatus
from mpilot.detect.env import detect_env
from mpilot.detect.local import LocalTree, open_local_tree
from mpilot.models.domain import Baseline, BaselineStop, Ecosystem
from mpilot.sandbox import images as im
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerDriver
from mpilot.sandbox.network import EgressProxyManager, EgressSetup
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.verify.baseline import run_baseline

pytestmark = pytest.mark.docker

SECOND_FLAKY = (
    "from pathlib import Path\n\n\n"
    "def test_also_fails_on_the_second_run_only() -> None:\n"
    '    counter = Path(__file__).resolve().parents[1] / ".flaky-count-2"\n'
    "    runs = int(counter.read_text()) + 1 if counter.exists() else 1\n"
    "    counter.write_text(str(runs))\n"
    "    assert runs != 2\n"
)


@pytest.fixture(scope="module")
def refs() -> dict[str, str]:
    c = docker.from_env(timeout=120)
    try:
        out = {}
        for spec in im.image_specs():
            if spec.key in ("proxy:1", "python:3.12", "node:22"):
                im.build_image(spec)
                out[spec.tag] = im.resolve_image_ref(c, spec.tag)
        return out
    finally:
        c.close()


@pytest.fixture
def baseline_of(
    client: docker.DockerClient,
    refs: dict[str, str],
    tmp_path: Path,
    run_id: RunId,
    run: Runner,
) -> Callable[[Path], tuple[Baseline, LocalTree]]:
    def make(repo: Path) -> tuple[Baseline, LocalTree]:
        tree = open_local_tree(repo)  # the base commit, read before anything runs
        env = detect_env(tree, image_ref=refs.__getitem__)
        egress = EgressSetup(
            manager=EgressProxyManager(client, resolve=lambda host: ["104.16.0.35"]),
            settings=SandboxSettings(),
            proxy_image=next(ref for tag, ref in refs.items() if "proxy" in tag),
        )
        driver = DockerDriver(client, cache_root=tmp_path / "cache", egress=egress)
        spec = make_spec(
            run_id,
            env.profile.image_digest,
            repo,
            cache_key=cache_key(env.profile.language, {"lock": repo.name.encode()}),
            pids=512,
            memory_gb=2,
        )
        box = run(driver.create(spec))
        try:
            ws = HostWorkspace(repo, sandbox=box)
            return run(run_baseline(box, ws, env, tree, run_id=run_id)), tree
        finally:
            run(box.destroy())

    return make


def unchanged(repo: Path, tree: LocalTree) -> bool:
    """Every file of the repository as it was; what runs add (installs, caches) aside."""
    entries = tree.snapshot().entries
    return all(
        hashlib.sha256((repo / p).read_bytes()).hexdigest() == e.sha256 for p, e in entries.items()
    )


def folder_of_tests(name: str) -> str:
    return "tests/" if FIXTURES[name].ecosystem is Ecosystem.PYTHON else "test/"


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_baseline_of_each_fixture(
    name: str,
    tmp_path: Path,
    baseline_of: Callable[[Path], tuple[Baseline, LocalTree]],
) -> None:
    fixture = FIXTURES[name]
    repo = materialize(name, tmp_path / name)
    baseline, tree = baseline_of(repo)

    assert len(baseline.runs) == 3, baseline
    assert baseline.test_count == fixture.tests
    assert baseline.flaky_ids == fixture.flaky
    assert len(baseline.passing_ids) == fixture.tests - len(fixture.failing) - len(fixture.flaky)
    assert not baseline.passing_ids & (fixture.failing | fixture.flaky)
    if fixture.failing:
        assert [p.kind for p in baseline.problems] == [BaselineStop.TESTS_RED]
        assert baseline.end_status() is RunStatus.END_BASELINE_RED
    else:
        assert baseline.problems == [], baseline.warnings
        assert baseline.end_status() is None
    assert baseline.test_file_hashes
    assert all(p.startswith(folder_of_tests(name)) for p in baseline.test_file_hashes)
    assert (baseline.runner_config is not None) is (fixture.ecosystem is Ecosystem.NODE)
    assert not any("changed test files" in w for w in baseline.warnings)
    # D4: measured where the repository installs a tool (pytest-cov in py-green, jest's own
    # in node-green), each with one function no test calls; "n/a" elsewhere, and not run for
    # a baseline that cannot be used.
    if name in ("py-green", "node-green"):
        assert baseline.coverage_pct is not None, baseline.warnings
        assert 50 < baseline.coverage_pct < 100
    else:
        assert baseline.coverage_pct is None
    assert any("coverage not measured" in w for w in baseline.warnings) is (name == "py-flaky")
    assert unchanged(repo, tree)
    assert not list(repo.glob("mpilot-*")), "the baseline left its files behind"
    assert not (repo / ".coverage").exists()


def test_more_than_five_percent_flaky_ends_the_baseline_red(
    tmp_path: Path, baseline_of: Callable[[Path], tuple[Baseline, LocalTree]]
) -> None:
    repo = materialize("py-flaky", tmp_path / "py-flakier")
    (repo / "tests" / "test_second_flaky.py").write_text(SECOND_FLAKY)
    baseline, tree = baseline_of(repo)

    assert len(baseline.flaky_ids) == 2  # 2 of 25 tests: 8%
    assert [p.kind for p in baseline.problems] == [BaselineStop.TOO_FLAKY]
    assert baseline.end_status() is RunStatus.END_BASELINE_RED
    assert unchanged(repo, tree)
