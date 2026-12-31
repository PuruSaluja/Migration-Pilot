"""P2-19: `mpilot selftest` passes on this host and fails when the isolation is taken away.

The acceptance is "fault-injected": each test below disables one protection for real (no gVisor,
a networked work container, a run network the host is on, a sandbox that leaves things behind)
and the matching check must fail. Needs the built python:3.12 and proxy images.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import docker
import pytest

from mpilot.config import SandboxSettings
from mpilot.sandbox import driver as driver_module
from mpilot.sandbox import images as im
from mpilot.sandbox import selftest as st
from mpilot.sandbox.driver import LABEL_RUN
from mpilot.sandbox.network import EgressProxyManager, NetworkSetupError
from mpilot.sandbox.selftest import CheckResult, Status

pytestmark = pytest.mark.docker

RUNS = Path(__file__).resolve().parents[2] / "runs"
FAKE_ADDRESS = "104.16.0.35"  # public; the denial checks never connect upstream


@pytest.fixture(scope="module")
def refs() -> dict[str, str]:
    client = docker.from_env(timeout=120)
    try:
        out = {}
        for spec in im.image_specs():
            if spec.key in ("proxy:1", "python:3.12"):
                im.build_image(spec)
                out[spec.key] = im.resolve_image_ref(client, spec.tag)
        return out
    finally:
        client.close()


@pytest.fixture
def client() -> Iterator[docker.DockerClient]:
    c = docker.from_env(timeout=120)
    before = _labelled(c)
    yield c
    # nothing the selftest made may be left, whatever the fault did
    left = _labelled(c) - before
    for container in c.containers.list(all=True, filters={"label": LABEL_RUN}):
        if container.id in left:
            container.remove(force=True, v=True)
    for network in c.networks.list(filters={"label": LABEL_RUN}):
        if network.id in left:
            network.remove()
    c.close()


def _labelled(client: docker.DockerClient) -> set[str]:
    containers = client.containers.list(all=True, filters={"label": LABEL_RUN})
    networks = client.networks.list(filters={"label": LABEL_RUN})
    return {str(x.id) for x in [*containers, *networks]}


def run(
    client: docker.DockerClient, refs: dict[str, str], **options: Any
) -> dict[str, CheckResult]:
    results = asyncio.run(
        st.run_selftest(
            client=client,
            python_image=refs["python:3.12"],
            proxy_image=refs["proxy:1"],
            settings=SandboxSettings(),
            runs_dir=options.pop("runs_dir", RUNS),
            resolve=lambda host: [FAKE_ADDRESS],
            **options,
        )
    )
    return {r.name: r for r in results}


def failed(results: dict[str, CheckResult]) -> set[str]:
    return {name for name, r in results.items() if r.status is Status.FAIL}


def test_this_host_passes_and_leaves_nothing(
    client: docker.DockerClient, refs: dict[str, str]
) -> None:
    before = _labelled(client)
    results = run(client, refs)
    assert failed(results) == set(), [r for r in results.values() if r.status is Status.FAIL]
    assert [r.name for r in results.values() if r.status is Status.SKIP] == [st.LOCKDOWN]
    expected = {st.ENGINE, st.RUNTIME, st.RUNS, st.EGRESS_NET, st.WORK_GVISOR, st.WORK_NETWORK}
    expected |= {st.WORK_HARDENED, st.INSTALL_GVISOR, st.INSTALL_ROUTE, st.INSTALL_HOST}
    expected |= {st.PROXY_DENIES, st.TEARDOWN, st.LOCKDOWN}
    assert set(results) == expected
    assert _labelled(client) == before
    assert not list(RUNS.glob("selftest-*"))


def test_without_gvisor_it_fails(client: docker.DockerClient, refs: dict[str, str]) -> None:
    results = run(client, refs, runsc_name="runsc-not-installed")
    assert {st.RUNTIME, st.WORK_GVISOR, st.INSTALL_GVISOR} <= failed(results)


def test_a_runtime_called_runsc_that_is_not_gvisor_fails(
    client: docker.DockerClient, refs: dict[str, str]
) -> None:
    results = run(client, refs, runsc_name="runc")  # registered and "working", but no gVisor
    assert results[st.RUNTIME].status is Status.PASS
    assert {st.WORK_GVISOR, st.INSTALL_GVISOR} <= failed(results)


class _Undropped:
    """`client.containers` that forgets `cap_drop`."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def create(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("cap_drop", None)
        return self._real.create(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_capabilities_that_are_not_dropped_fail(
    client: docker.DockerClient, refs: dict[str, str]
) -> None:
    """The process is not root, so its effective set is empty all the same."""
    results = run(_NetworkedClient(client, _Undropped), refs)  # type: ignore[arg-type]
    assert st.WORK_HARDENED in failed(results)
    assert "CapBnd" in results[st.WORK_HARDENED].detail


def test_an_install_that_never_ran_is_not_a_refused_one(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both installs failing at once used to count as "the queued install was refused"."""
    real = driver_module.DockerSandbox.fetch

    async def broken(self: Any, argv: list[str], **options: Any) -> Any:
        if argv in (["sleep", "30"], ["true"]):
            raise RuntimeError("no allowlisted host resolved: fault injected")
        return await real(self, argv, **options)

    monkeypatch.setattr(driver_module.DockerSandbox, "fetch", broken)
    results = run(client, refs)
    assert failed(results) == {st.TEARDOWN}
    assert "no install was seen running" in results[st.TEARDOWN].detail
    assert "not refused" in results[st.TEARDOWN].detail


class _Networked:
    """`client.containers` that gives every container asked for with no network a network."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def create(self, *args: Any, **kwargs: Any) -> Any:
        if kwargs.get("network_mode") == "none":
            del kwargs["network_mode"]
            kwargs["network"] = "bridge"
        return self._real.create(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _NetworkedClient:
    def __init__(self, real: docker.DockerClient, containers: Any = None) -> None:
        self._real = real
        self.containers = (containers or _Networked)(real.containers)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_a_work_container_with_a_network_fails(
    client: docker.DockerClient, refs: dict[str, str]
) -> None:
    results = run(_NetworkedClient(client), refs)  # type: ignore[arg-type]
    assert st.WORK_NETWORK in failed(results)


def _plain_internal_network(client: docker.DockerClient, run_id: Any) -> str:
    """An internal network as Docker makes it by default: the host has an address on it."""
    name = f"mpilot-int-{run_id}-{secrets.token_hex(4)}"
    client.networks.create(name, driver="bridge", internal=True, labels={LABEL_RUN: str(run_id)})
    return name


def test_a_plain_internal_network_is_refused_so_it_fails(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(driver_module, "create_internal_network", _plain_internal_network)
    results = run(client, refs)
    assert {st.INSTALL_ROUTE, st.INSTALL_HOST, st.PROXY_DENIES} <= failed(results)
    assert "isolated" in results[st.INSTALL_HOST].detail


def test_the_host_is_found_on_a_plain_internal_network_even_if_nothing_refuses_it(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the proxy manager's own refusal gone too, the probe itself must reach the host."""

    def lax(self: EgressProxyManager, run_id: Any, name: str) -> str:
        return str(client.networks.get(name).attrs["IPAM"]["Config"][0]["Subnet"])

    monkeypatch.setattr(driver_module, "create_internal_network", _plain_internal_network)
    monkeypatch.setattr(EgressProxyManager, "_internal_subnet", lax)
    results = run(client, refs)
    assert st.INSTALL_HOST in failed(results), results[st.INSTALL_HOST]
    assert "reached" in results[st.INSTALL_HOST].detail


def test_a_run_network_left_behind_fails(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        driver_module.DockerSandbox, "_remove_run_network", lambda self, network: None
    )
    results = run(client, refs)
    assert st.TEARDOWN in failed(results)


def test_a_runs_directory_on_the_root_filesystem_fails(
    client: docker.DockerClient, refs: dict[str, str], tmp_path: Path
) -> None:
    results = run(client, refs, runs_dir=tmp_path)
    assert st.RUNS in failed(results)


def test_a_broken_probe_fails_its_checks_rather_than_passing(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(st, "PROBE", "raise SystemExit(3)")
    results = run(client, refs)
    assert {st.WORK_GVISOR, st.WORK_NETWORK, st.WORK_HARDENED, st.INSTALL_HOST} <= failed(results)


def test_a_network_setup_error_is_a_failure_not_a_crash(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: EgressProxyManager) -> str:
        raise NetworkSetupError("network mpilot-egress allows inter-container traffic")

    monkeypatch.setattr(EgressProxyManager, "ensure_egress_network", broken)
    results = run(client, refs)
    assert st.EGRESS_NET in failed(results)
    assert "inter-container" in results[st.EGRESS_NET].detail


def test_an_install_that_runs_after_destroy_fails(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = driver_module.DockerSandbox.fetch

    async def lets_it_run(self: Any, argv: list[str], **options: Any) -> Any:
        if argv == ["true"]:  # the queued install: not refused
            return SimpleNamespace(result=None)
        return await real(self, argv, **options)

    monkeypatch.setattr(driver_module.DockerSandbox, "fetch", lets_it_run)
    results = run(client, refs)
    assert failed(results) == {st.TEARDOWN}
    assert "not refused" in results[st.TEARDOWN].detail


def test_a_destroy_that_raises_fails(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = driver_module.DockerSandbox.destroy

    async def broken(self: Any) -> None:
        if self._egress is None:  # an install container's sandbox: its cleanup must work
            return await real(self)
        raise RuntimeError("cannot destroy: fault injected")

    monkeypatch.setattr(driver_module.DockerSandbox, "destroy", broken)
    results = run(client, refs)  # the leftovers are still removed, by reap
    assert failed(results) == {st.TEARDOWN}, [
        r for r in results.values() if r.status is Status.FAIL
    ]
    assert "fault injected" in results[st.TEARDOWN].detail


def test_an_engine_too_old_and_a_sandbox_that_cannot_start_fail_every_check_they_block(
    client: docker.DockerClient, refs: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def old(client: object) -> None:
        raise NetworkSetupError("Docker Engine 27.0 is too old")

    def broken(self: object) -> None:
        raise RuntimeError("no runtime: fault injected")

    monkeypatch.setattr(st, "require_isolated_gateway_support", old)
    monkeypatch.setattr(driver_module.DockerDriver, "detect_runtime", broken)
    results = run(client, refs)
    inside = {st.WORK_GVISOR, st.WORK_NETWORK, st.WORK_HARDENED, st.INSTALL_GVISOR}
    inside |= {st.INSTALL_ROUTE, st.INSTALL_HOST, st.PROXY_DENIES, st.TEARDOWN}
    assert failed(results) == inside | {st.ENGINE, st.RUNTIME}
