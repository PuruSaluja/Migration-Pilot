"""P2-19 (SPEC §13.1): the judging rules of `mpilot selftest`, and its command line.

Every rule is fail-closed: a check passes only on an observation that says so. The Docker side,
with its fault injections, is in `test_selftest_docker.py`.
"""

from __future__ import annotations

import errno
import json
from typing import Any

import pytest
from typer.testing import CliRunner

from mpilot import cli
from mpilot.sandbox import selftest as st
from mpilot.sandbox.selftest import CheckResult, Status

GVISOR = {"release": "4.19.0-gvisor", "dmesg": "[    0.000000] Starting gVisor...\n"}
RUNC = {"release": "6.8.0-generic", "dmesg": ""}
NO_CAPS = dict.fromkeys(("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"), "0000000000000000")
HARDENED = {"uid": 1000, "caps": NO_CAPS, "no_new_privs": "1", "write": "EROFS"}
#: One on-link route, as /proc/net/route prints it: 172.20.0.0 with no gateway.
ON_LINK = ["000014AC", "00000000"]
CUT_OFF = {
    "interfaces": ["lo"],
    "dns": {"registry.npmjs.org": "gaierror"},
    "tcp": {"1.1.1.1:443": "ENETUNREACH"},
}


def work(**changes: Any) -> dict[str, Any]:
    return {**GVISOR, **HARDENED, **CUT_OFF, **changes}


HOST = "172.20.0.1"


def host(outcome: str = "timeout", outside: str = "ENETUNREACH") -> dict[str, str]:
    ports = {f"{HOST}:{port}": "timeout" for port in (22, 53, 443, 2375)}
    return {"1.1.1.1:443": outside, **ports, f"{HOST}:22": outcome}


def install(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        **GVISOR,
        "dns": {"registry.npmjs.org": "gaierror"},
        "tcp": host(),
        "routes": [ON_LINK],
        "routes6": [],
        "ipv6": [],
        "containers": ["172.20.0.3", "172.20.0.2"],
        "proxy": {
            "example.com:443": "HTTP/1.1 403 Forbidden",
            "1.1.1.1:443": "HTTP/1.1 403 Forbidden",
        },
    }
    return {**base, **changes}


def statuses(results: list[CheckResult]) -> dict[str, Status]:
    return {r.name: r.status for r in results}


def test_a_hardened_cut_off_gvisor_container_passes() -> None:
    results = st.judge_work(work(), platform="linux")
    assert set(statuses(results).values()) == {Status.PASS}
    assert len(results) == 3


@pytest.mark.parametrize(
    ("changes", "failed"),
    [
        (RUNC, st.WORK_GVISOR),
        ({"release": None, "dmesg": None}, st.WORK_GVISOR),
        ({"interfaces": ["lo", "eth0"]}, st.WORK_NETWORK),
        ({"interfaces": []}, st.WORK_NETWORK),
        ({"interfaces": None}, st.WORK_NETWORK),
        ({"dns": {"registry.npmjs.org": "ok 104.16.0.1"}}, st.WORK_NETWORK),
        ({"dns": {}}, st.WORK_NETWORK),
        ({"tcp": {"1.1.1.1:443": "connected"}}, st.WORK_NETWORK),
        ({"tcp": {"1.1.1.1:443": "ECONNREFUSED"}}, st.WORK_NETWORK),
        ({"tcp": {}}, st.WORK_NETWORK),
        ({"uid": 0}, st.WORK_HARDENED),
        ({"uid": None}, st.WORK_HARDENED),
        ({"caps": {**NO_CAPS, "CapEff": "00000000a80425fb"}}, st.WORK_HARDENED),
        # not dropped, though a non-root process has none in effect
        ({"caps": {**NO_CAPS, "CapBnd": "00000000a80425fb"}}, st.WORK_HARDENED),
        ({"caps": {k: v for k, v in NO_CAPS.items() if k != "CapBnd"}}, st.WORK_HARDENED),
        ({"caps": {**NO_CAPS, "CapAmb": ""}}, st.WORK_HARDENED),
        ({"caps": None}, st.WORK_HARDENED),
        # only a read-only mount says EROFS: these would hide a writable root
        ({"write": "ENOENT"}, st.WORK_HARDENED),
        ({"write": "EACCES"}, st.WORK_HARDENED),
        ({"write": "EDQUOT"}, st.WORK_HARDENED),
        ({"no_new_privs": "0"}, st.WORK_HARDENED),
        ({"write": "ok"}, st.WORK_HARDENED),
        ({"write": None}, st.WORK_HARDENED),
    ],
)
def test_each_weakness_of_the_work_container_fails_its_check(
    changes: dict[str, Any], failed: str
) -> None:
    results = statuses(st.judge_work(work(**changes), platform="linux"))
    assert results[failed] is Status.FAIL
    assert [n for n, s in results.items() if s is Status.FAIL] == [failed]


def test_without_gvisor_off_linux_is_a_warning_not_a_failure() -> None:
    results = statuses(st.judge_work(work(**RUNC), platform="darwin"))
    assert results[st.WORK_GVISOR] is Status.WARN


def test_a_cut_off_install_container_behind_a_denying_proxy_passes() -> None:
    results = st.judge_install(
        install(),
        platform="linux",
        host=["172.20.0.1"],
        denials=["host_not_allowlisted"],
        bridge=[],
    )
    assert set(statuses(results).values()) == {Status.PASS}
    assert len(results) == 4


@pytest.mark.parametrize(
    ("changes", "failed"),
    [
        (RUNC, st.INSTALL_GVISOR),
        ({"dns": {"registry.npmjs.org": "ok 104.16.0.1"}}, st.INSTALL_ROUTE),
        ({"tcp": host(outside="connected")}, st.INSTALL_ROUTE),
        ({"tcp": {k: v for k, v in host().items() if k != "1.1.1.1:443"}}, st.INSTALL_ROUTE),
        # a packet-dropping firewall makes every attempt time out; the table still tells
        ({"tcp": host(outside="timeout"), "routes": [["00000000", "010014AC"]]}, st.INSTALL_ROUTE),
        ({"routes": [ON_LINK, ["0000000A", "010014AC"]]}, st.INSTALL_ROUTE),
        ({"routes": None}, st.INSTALL_ROUTE),
        ({"routes": []}, st.INSTALL_ROUTE),
        ({"routes6": ["0" * 32 + "/00"]}, st.INSTALL_ROUTE),
        ({"routes6": None}, st.INSTALL_ROUTE),  # not observed is not "none"
        ({"ipv6": None}, st.INSTALL_ROUTE),
        ({"ipv6": ["eth0"]}, st.INSTALL_ROUTE),
        # anything that answers is the host answering, a refusal included
        ({"tcp": host("ECONNREFUSED")}, st.INSTALL_HOST),
        ({"tcp": host("connected")}, st.INSTALL_HOST),
        ({"tcp": host("ECONNRESET")}, st.INSTALL_HOST),
        ({"tcp": {k: v for k, v in host().items() if k != f"{HOST}:53"}}, st.INSTALL_HOST),
        ({"tcp": {"1.1.1.1:443": "timeout"}}, st.INSTALL_HOST),
        ({"proxy": {"example.com:443": "HTTP/1.1 200 Connection established"}}, st.PROXY_DENIES),
        ({"proxy": {}}, st.PROXY_DENIES),
        ({"proxy": {"example.com:443": "OSError: refused"}}, st.PROXY_DENIES),
    ],
)
def test_each_weakness_of_the_install_container_fails_its_check(
    changes: dict[str, Any], failed: str
) -> None:
    results = statuses(
        st.judge_install(
            install(**changes),
            platform="linux",
            host=["172.20.0.1"],
            denials=["host_not_allowlisted"],
            bridge=[],
        )
    )
    assert results[failed] is Status.FAIL
    assert [n for n, s in results.items() if s is Status.FAIL] == [failed]


def test_a_denial_the_proxy_did_not_record_fails() -> None:
    results = statuses(
        st.judge_install(install(), platform="linux", host=["172.20.0.1"], denials=[], bridge=[])
    )
    assert results[st.PROXY_DENIES] is Status.FAIL


def test_a_container_holding_the_gateway_address_is_not_the_host() -> None:
    seen = install(
        tcp={**host("ECONNREFUSED"), **{f"10.0.0.1:{p}": "timeout" for p in st._HOST_PORTS}}
    )
    seen["containers"] = [HOST, "172.20.0.2"]
    results = st.judge_install(
        seen, platform="linux", host=[HOST, "10.0.0.1"], denials=["host_not_allowlisted"], bridge=[]
    )
    assert statuses(results)[st.INSTALL_HOST] is Status.PASS


def test_no_host_address_to_try_is_a_failure_not_a_pass() -> None:
    results = statuses(
        st.judge_install(
            install(), platform="linux", host=[], denials=["host_not_allowlisted"], bridge=[]
        )
    )
    assert results[st.INSTALL_HOST] is Status.FAIL


def test_passed_means_no_failure_and_a_skip_or_warning_is_not_one() -> None:
    ok = [
        CheckResult("a", Status.PASS),
        CheckResult("b", Status.WARN),
        CheckResult("c", Status.SKIP),
    ]
    assert st.passed(ok)
    assert not st.passed([*ok, CheckResult("d", Status.FAIL)])
    assert not st.passed([])


@pytest.mark.parametrize(
    ("results", "code"),
    [
        ([CheckResult("docker engine", Status.PASS, "29.0")], 0),
        ([CheckResult("work container runs on gVisor", Status.FAIL, "not gVisor")], 1),
    ],
)
def test_the_command_prints_each_check_and_exits_by_the_result(
    monkeypatch: pytest.MonkeyPatch, results: list[CheckResult], code: int
) -> None:
    async def fake(config: object) -> list[CheckResult]:
        return results

    monkeypatch.setattr(cli, "_selftest_results", fake)
    out = CliRunner().invoke(cli.app, ["selftest"])
    assert out.exit_code == code
    for result in results:
        assert f"{result.status.value.upper():4}  {result.name}: {result.detail}" in out.stdout
    assert ("passed" if code == 0 else "FAILED") in out.stdout.splitlines()[-1]


def test_a_host_without_docker_or_images_fails_with_one_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake(config: object) -> list[CheckResult]:
        raise cli.ImageError("mpilot/proxy:1: not built on this host")

    monkeypatch.setattr(cli, "_selftest_results", fake)
    out = CliRunner().invoke(cli.app, ["selftest"])
    assert out.exit_code == 1
    assert "not built on this host" in out.stdout


def test_one_unlisted_host_let_through_fails_even_when_the_other_is_denied() -> None:
    answers = {
        "example.com:443": "HTTP/1.1 200 Connection established",
        "1.1.1.1:443": "HTTP/1.1 403 Forbidden",
    }
    results = st.judge_install(
        install(proxy=answers),
        platform="linux",
        host=[HOST],
        denials=["host_not_allowlisted"],
        bridge=[],
    )
    assert statuses(results)[st.PROXY_DENIES] is Status.FAIL


def test_a_run_without_a_network_has_no_gateway_to_try() -> None:
    class NoNetworks:
        class networks:  # noqa: N801  (stands in for `client.networks`)
            @staticmethod
            def list(filters: object) -> list[object]:
                return []

    with pytest.raises(RuntimeError, match="one run network, found 0"):
        st._run_gateway(NoNetworks(), st.new_run_id())  # type: ignore[arg-type]


@pytest.mark.parametrize("missing", ["routes6", "ipv6"])
def test_ipv6_that_was_not_reported_fails(missing: str) -> None:
    seen = install()
    del seen[missing]
    results = st.judge_install(
        seen, platform="linux", host=[HOST], denials=["host_not_allowlisted"], bridge=[]
    )
    assert statuses(results)[st.INSTALL_ROUTE] is Status.FAIL


@pytest.mark.parametrize(
    ("error", "told"), [(FileNotFoundError(), []), (PermissionError(), None), (OSError(), None)]
)
def test_the_probe_reports_no_ipv6_only_when_the_kernel_has_none(
    error: OSError,
    told: list[str] | None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fake_open(path: str, *args: Any) -> Any:
        if path in ("/proc/net/if_inet6", "/proc/net/ipv6_route"):
            raise error
        if path.startswith("/var/tmp"):  # noqa: S108  (the probe's own write, kept off this host)
            raise OSError(errno.EROFS, "read-only")
        return open(path, *args)

    monkeypatch.setattr("sys.argv", ["probe", "{}"])
    exec(compile(st.PROBE, "probe", "exec"), {"open": fake_open})  # noqa: S102  (our own script)
    seen = json.loads(capsys.readouterr().out)
    assert (seen["ipv6"], seen["routes6"]) == (told, told)


LINK_LOCAL = "fe80::42:acff:fe14:1"


@pytest.mark.parametrize(
    ("bridge", "changes", "status"),
    [
        ([], {}, Status.PASS),
        (["172.20.0.1"], {}, Status.FAIL),  # though every attempt to reach it timed out
        (["fd00::1"], {}, Status.FAIL),
        ([LINK_LOCAL], {}, Status.PASS),  # the kernel's own; no use to a member without IPv6
        ([LINK_LOCAL], {"ipv6": ["eth0"]}, Status.FAIL),
        ([LINK_LOCAL], {"ipv6": None}, Status.FAIL),
    ],
)
def test_the_host_on_the_run_network_is_seen_from_the_host(
    bridge: list[str], changes: dict[str, Any], status: Status
) -> None:
    results = st.judge_install(
        install(**changes),
        platform="linux",
        host=[HOST],
        denials=["host_not_allowlisted"],
        bridge=bridge,
    )
    assert statuses(results)[st.INSTALL_HOST] is status


def test_interface_addresses_are_read_and_a_missing_interface_is_an_error() -> None:
    assert "127.0.0.1" in st._interface_addresses("lo")
    with pytest.raises(OSError, match=r"no-such|No such|interface"):
        st._interface_addresses("no-such-if")
