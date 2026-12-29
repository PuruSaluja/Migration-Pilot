"""P2-16 (FR-4): each offline fixture behaves as labelled in the real sandbox.

Detected commands only: install (its network part through the egress proxy, with a resolver
that answers addresses nothing connects to, so no registry can be reached), then build,
typecheck and three JUnit test runs in the work container, which has no network.
Needs `scripts/fetch-fixture-deps.py` to have been run once.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import docker
import pytest
from docker_helpers import NONE, Runner, client, make_spec, run, run_id  # noqa: F401
from fixture_repos import FIXTURES, materialize

from mpilot.config import SandboxSettings
from mpilot.core.types import RunId
from mpilot.detect.env import detect_env
from mpilot.detect.local import open_local_tree
from mpilot.models.domain import Ecosystem
from mpilot.sandbox import images as im
from mpilot.sandbox.cache import cache_key
from mpilot.sandbox.driver import DockerDriver, DockerSandbox
from mpilot.sandbox.network import EgressProxyManager, EgressSetup
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.verify.install import install
from mpilot.verify.junit import parse_junit
from mpilot.verify.results import CaseOutcome
from mpilot.verify.results import Runner as ResultRunner

pytestmark = pytest.mark.docker

FAKE_ADDRESS = "104.16.0.35"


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


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_fixture_behaves_as_labelled(
    name: str,
    client: docker.DockerClient,
    refs: dict[str, str],
    tmp_path: Path,
    run_id: RunId,
    run: Runner,
) -> None:
    fixture = FIXTURES[name]
    repo = materialize(name, tmp_path / "workspace")
    env = detect_env(open_local_tree(repo), image_ref=refs.__getitem__)
    egress = EgressSetup(
        manager=EgressProxyManager(client, resolve=lambda host: [FAKE_ADDRESS]),
        settings=SandboxSettings(),
        proxy_image=next(ref for tag, ref in refs.items() if "proxy" in tag),
    )
    driver = DockerDriver(client, cache_root=tmp_path / "cache", egress=egress)
    key = cache_key(env.profile.language, {"lock": name.encode()})
    spec = make_spec(run_id, env.profile.image_digest, repo, cache_key=key, pids=512, memory_gb=2)
    box = run(driver.create(spec))
    assert isinstance(box, DockerSandbox)

    def sh(cmd: str, exec_env: Any = None) -> Any:
        return run(box.exec(["sh", "-c", cmd], network=NONE, timeout_s=300, env=exec_env))

    try:
        host = HostWorkspace(repo, sandbox=box)
        installed = run(install(box, host, env, open_local_tree(repo)))
        assert installed.exit_code == 0, installed
        assert box.last_egress is not None
        asked = {e.target for e in box.last_egress.events if e.event != "ready"}
        # pip checks for a newer pip (`GET /simple/pip/`) after installing: its
        # `--no-index` comes from requirements.txt, which that check does not read. It fails
        # against the fake address and pip carries on; every package came from vendor/.
        allowed = {"pypi.org:443"} if fixture.ecosystem is Ecosystem.PYTHON else set()
        assert asked <= allowed, f"the install asked for something outside vendor/: {asked}"

        for cmd in (env.profile.build_cmd, env.profile.typecheck_cmd):
            if cmd is not None:
                built = sh(cmd)
                assert built.exit_code == 0, built

        junit = env.junit("junit.xml")
        assert junit is not None
        runner = ResultRunner.PYTEST if fixture.ecosystem is Ecosystem.PYTHON else ResultRunner.JEST
        runs: list[dict[str, CaseOutcome]] = []
        for _ in range(3):
            res = sh(junit.cmd, exec_env=dict(junit.env))
            report = repo / junit.output_path
            parsed = parse_junit(report.read_bytes(), runner)
            report.unlink()  # the next run must write its own
            outcomes = {c.test_id: c.outcome for c in parsed.cases}
            assert len(outcomes) == len(parsed.cases) == fixture.tests, res
            failed = {i for i, o in outcomes.items() if o is not CaseOutcome.PASSED}
            assert (res.exit_code == 0) is (not failed), res
            runs.append(outcomes)
    finally:
        run(box.destroy())

    failed_in = [{i for i, o in r.items() if o is not CaseOutcome.PASSED} for r in runs]
    always = set(fixture.failing)
    assert failed_in == [always, always | fixture.flaky, always]
    # FR-4: at most 5% flaky is reported and judged around; more would end the baseline.
    assert len(fixture.flaky) <= fixture.tests * 0.05
