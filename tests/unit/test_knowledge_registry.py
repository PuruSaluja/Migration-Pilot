"""P3-01 (FR-1, §11.4, A8): the npm and PyPI registry client, and the host-side fetch it uses.

The documents here have the registries' real shapes, cut down (`respx` answers for them); the
two `network` tests at the end check those shapes against the real registries.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import respx

from mpilot.core.errors import InputError
from mpilot.knowledge.base import RegistryClient, RegistryInfo
from mpilot.knowledge.fetch import Fetcher, FetchError, NotFoundError
from mpilot.knowledge.registry import (
    HttpRegistryClient,
    RegistryError,
    UnknownPackageError,
)
from mpilot.models.domain import Ecosystem

NPM = "https://registry.npmjs.org"
PYPI = "https://pypi.org/pypi"


def lookup(name: str, ecosystem: Ecosystem = Ecosystem.NODE) -> RegistryInfo:
    return asyncio.run(HttpRegistryClient().lookup(name, ecosystem))


def npm_doc(
    name: str = "pkg",
    versions: dict[str, dict[str, Any]] | None = None,
    latest: str | None = "1.2.0",
    **extra: Any,
) -> dict[str, Any]:
    versions = versions if versions is not None else {"1.0.0": {}, "1.2.0": {}}
    times = {v: f"2024-01-{i + 1:02d}T10:00:00.000Z" for i, v in enumerate(versions)}
    times.update(created="2024-01-01T00:00:00.000Z", modified="2024-02-01T00:00:00.000Z")
    return {
        "name": name,
        "dist-tags": {"latest": latest} if latest else {},
        "versions": versions,
        "time": times,
        **extra,
    }


def npm(doc: dict[str, Any], name: str = "pkg") -> RegistryInfo:
    with respx.mock:
        respx.get(f"{NPM}/{name}").respond(json=doc)
        return lookup(name)


def file(at: str = "2024-03-01T12:00:00.000000Z", *, yanked: bool = False) -> dict[str, Any]:
    return {"upload_time_iso_8601": at, "yanked": yanked, "filename": "x.tar.gz"}


def pypi_doc(releases: dict[str, list[dict[str, Any]]], **info: Any) -> dict[str, Any]:
    return {"info": {"name": "Pkg_Name", "classifiers": [], **info}, "releases": releases}


def pypi(doc: dict[str, Any], name: str = "pkg-name") -> RegistryInfo:
    with respx.mock:
        respx.get(f"{PYPI}/{name}/json").respond(json=doc)
        return lookup(name, Ecosystem.PYTHON)


# ---------------------------------------------------------------- npm


def test_it_is_a_registry_client() -> None:
    assert isinstance(HttpRegistryClient(), RegistryClient)


def test_npm_versions_are_sorted_by_semver_rules() -> None:
    names = [
        "10.0.0",
        "2.0.0",
        "1.0.0",
        "1.0.0-rc.10",
        "1.0.0-rc.2",
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.10.0",
        "1.2.0",
    ]
    info = npm(npm_doc(versions={v: {} for v in names}, latest="10.0.0"))
    assert info.versions == (
        "1.0.0-alpha",
        "1.0.0-alpha.1",
        "1.0.0-alpha.beta",
        "1.0.0-beta",
        "1.0.0-rc.2",
        "1.0.0-rc.10",
        "1.0.0",
        "1.2.0",
        "1.10.0",
        "2.0.0",
        "10.0.0",
    )


def test_npm_entries_that_are_not_versions_are_left_out() -> None:
    info = npm(npm_doc(versions={"1.0.0": {}, "latest": {}, "1.0": {}, "v2": {}}, latest="1.0.0"))
    assert info.versions == ("1.0.0",)


def test_npm_latest_stable_is_the_latest_tag() -> None:
    """The publisher's `latest`, not the highest number: a 3.x line may still be `next`."""
    info = npm(npm_doc(versions={"2.5.0": {}, "3.0.0": {}}, latest="2.5.0"))
    assert info.latest_stable == "2.5.0"


@pytest.mark.parametrize(
    ("versions", "latest", "expected"),
    [
        ({"1.0.0": {}, "2.0.0-beta.1": {}}, "2.0.0-beta.1", "1.0.0"),  # a prerelease tag
        ({"1.0.0": {}, "1.1.0": {}, "2.0.0-rc.1": {}}, None, "1.1.0"),  # no tag
        ({"1.0.0": {}, "1.1.0": {}}, "9.9.9", "1.1.0"),  # a tag naming nothing
        ({"1.0.0": {}, "1.1.0": {"deprecated": "broken"}}, "1.1.0", "1.0.0"),
        ({"1.0.0": {"deprecated": "old"}, "1.1.0": {"deprecated": "old"}}, "1.1.0", "1.1.0"),
        ({"1.0.0": {"deprecated": "old"}}, None, "1.0.0"),
        ({"2.0.0-rc.1": {}}, "2.0.0-rc.1", None),  # nothing stable
    ],
)
def test_npm_latest_stable_never_picks_a_prerelease(
    versions: dict[str, dict[str, Any]], latest: str | None, expected: str | None
) -> None:
    assert npm(npm_doc(versions=versions, latest=latest)).latest_stable == expected


def test_npm_deprecated_versions_are_flagged() -> None:
    versions = {"1.0.0": {"deprecated": "use 2"}, "1.1.0": {"deprecated": ""}, "1.2.0": {}}
    info = npm(npm_doc(versions=versions))
    assert info.deprecated == {"1.0.0"}  # an empty message is how a deprecation is withdrawn
    assert info.yanked == frozenset()


def test_npm_publish_times_license_and_peers_are_read() -> None:
    meta = {"license": "MIT", "peerDependencies": {"react": "^18.0.0"}}
    info = npm(npm_doc(versions={"1.0.0": {"license": "GPL-3.0-only"}, "1.2.0": meta}))
    assert info.published_at == {
        "1.0.0": datetime(2024, 1, 1, 10, tzinfo=UTC),
        "1.2.0": datetime(2024, 1, 2, 10, tzinfo=UTC),
    }
    assert info.license_spdx == "MIT"  # of latest_stable
    assert info.peer_deps == {"react": "^18.0.0"}
    assert (info.package, info.ecosystem) == ("pkg", Ecosystem.NODE)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"license": "Apache-2.0"}, "Apache-2.0"),
        ({"license": "(MIT OR Apache-2.0)"}, "(MIT OR Apache-2.0)"),
        ({"license": {"type": "ISC", "url": "x"}}, "ISC"),
        ({"licenses": [{"type": "BSD-3-Clause"}]}, "BSD-3-Clause"),
        ({"licenses": [{"type": "MIT"}, {"type": "GPL-2.0-only"}]}, None),  # which applies?
        ({"license": "UNLICENSED"}, None),
        ({"license": "SEE LICENSE IN LICENSE.md"}, None),
        ({"license": "x" * 200}, None),
        ({"license": 7}, None),
        ({}, None),
    ],
)
def test_npm_license_shapes(fields: dict[str, Any], expected: str | None) -> None:
    assert npm(npm_doc(versions={"1.2.0": fields})).license_spdx == expected


def test_npm_license_falls_back_to_the_package_document() -> None:
    assert npm(npm_doc(license="MIT")).license_spdx == "MIT"


def test_npm_scoped_names_are_encoded() -> None:
    with respx.mock:
        route = respx.get(f"{NPM}/@scope%2Fpkg").respond(json=npm_doc("@scope/pkg"))
        assert lookup("@scope/pkg").package == "@scope/pkg"
    assert route.calls.last.request.url.raw_path == b"/@scope%2Fpkg"


def test_npm_bad_times_and_peers_are_dropped_not_fatal() -> None:
    doc = npm_doc(versions={"1.2.0": {"peerDependencies": {"a": 1, "b": "^2"}}})
    doc["time"] = {"1.2.0": "yesterday"}
    info = npm(doc)
    assert (info.published_at, info.peer_deps) == ({}, {"b": "^2"})


# ---------------------------------------------------------------- PyPI


def test_pypi_versions_are_sorted_and_prereleases_excluded_from_latest() -> None:
    releases = {v: [file()] for v in ("2.0", "10.0", "1.0.post1", "1.0", "11.0rc1", "11.0.dev0")}
    info = pypi(pypi_doc(releases))
    assert info.versions == ("1.0", "1.0.post1", "2.0", "10.0", "11.0.dev0", "11.0rc1")
    assert info.latest_stable == "10.0"


def test_pypi_a_yanked_release_is_flagged_and_never_latest() -> None:
    releases = {
        "1.0": [file()],
        "1.1": [file(yanked=True), file(yanked=True)],
        "1.2": [file(yanked=True), file()],  # one file still installable
        "2.0": [file(yanked=True)],
    }
    info = pypi(pypi_doc(releases))
    assert info.yanked == {"1.1", "2.0"}
    assert info.latest_stable == "1.2"
    assert pypi(pypi_doc({"1.0": [file(yanked=True)]})).latest_stable is None


def test_pypi_releases_without_files_or_a_version_are_left_out() -> None:
    info = pypi(pypi_doc({"1.0": [file()], "1.1": [], "2.0-custom-thing": [file()]}))
    assert info.versions == ("1.0",)


def test_pypi_published_at_is_the_first_upload() -> None:
    releases = {
        "1.0": [file("2024-03-02T00:00:00.000000Z"), file("2024-03-01T12:30:00.000000Z")],
        "1.1": [{"yanked": False}],  # no time
    }
    info = pypi(pypi_doc(releases))
    assert info.published_at == {"1.0": datetime(2024, 3, 1, 12, 30, tzinfo=UTC)}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"license_expression": "MIT AND Apache-2.0"}, "MIT AND Apache-2.0"),
        ({"license": "MIT"}, "MIT"),
        ({"license": "Apache 2.0"}, "Apache-2.0"),
        ({"license": "BSD-3-Clause"}, "BSD-3-Clause"),
        ({"classifiers": ["License :: OSI Approved :: MIT License"]}, "MIT"),
        ({"license": "Some long licence text\n" * 40}, None),
        ({"license": "BSD"}, None),  # which BSD? not guessed
        ({"classifiers": ["License :: OSI Approved :: BSD License"]}, None),
        (
            {
                "classifiers": [
                    "License :: OSI Approved :: MIT License",
                    "License :: OSI Approved :: Apache Software License",
                ]
            },
            None,
        ),
        ({"license": "UNKNOWN"}, None),
        ({}, None),
    ],
)
def test_pypi_license_shapes(fields: dict[str, Any], expected: str | None) -> None:
    assert pypi(pypi_doc({"1.0": [file()]}, **fields)).license_spdx == expected


def test_pypi_names_are_normalized() -> None:
    with respx.mock:
        respx.get(f"{PYPI}/pkg-name/json").respond(json=pypi_doc({"1.0": [file()]}))
        info = lookup("Pkg.Name", Ecosystem.PYTHON)
    assert (info.package, info.ecosystem) == ("pkg-name", Ecosystem.PYTHON)


# ---------------------------------------------------------------- unknown, bad and broken


@pytest.mark.parametrize("ecosystem", [Ecosystem.NODE, Ecosystem.PYTHON])
def test_an_unknown_package_exits_2(ecosystem: Ecosystem) -> None:
    url = f"{NPM}/nope" if ecosystem is Ecosystem.NODE else f"{PYPI}/nope/json"
    with respx.mock:
        respx.get(url).respond(404)
        with pytest.raises(UnknownPackageError, match="nope") as caught:
            lookup("nope", ecosystem)
    assert isinstance(caught.value, InputError)


def test_an_unpublished_npm_package_is_unknown() -> None:
    with pytest.raises(UnknownPackageError):
        npm({"name": "pkg", "time": {"unpublished": {}}})


def test_a_pypi_project_with_no_release_is_unknown() -> None:
    with pytest.raises(UnknownPackageError):
        pypi(pypi_doc({"1.0": []}))


@pytest.mark.parametrize(
    ("ecosystem", "name"),
    [
        (Ecosystem.NODE, "../etc/passwd"),
        (Ecosystem.NODE, "a/b"),
        (Ecosystem.NODE, "@scope"),
        (Ecosystem.NODE, ".hidden"),
        (Ecosystem.NODE, "a b"),
        (Ecosystem.NODE, "a?x=1"),
        (Ecosystem.NODE, ""),
        (Ecosystem.NODE, "x" * 215),
        (Ecosystem.PYTHON, "a/b"),
        (Ecosystem.PYTHON, "-a"),
        (Ecosystem.PYTHON, "a#"),
        (Ecosystem.JAVA, "junit"),
    ],
)
def test_a_name_that_cannot_be_a_package_is_refused_without_a_request(
    ecosystem: Ecosystem, name: str
) -> None:
    with respx.mock(assert_all_called=False) as router:
        with pytest.raises(InputError):
            lookup(name, ecosystem)
        assert not router.calls


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(429),
        httpx.Response(200, text="<html>maintenance</html>"),
        httpx.Response(200, json=["not", "a", "document"]),
        httpx.Response(200, text="[" * 100_000),
        httpx.Response(200, json={"name": "other", "versions": {"1.0.0": {}}}),
        httpx.Response(200, json={"name": "pkg", "versions": ["1.0.0"]}),
        httpx.Response(200, json={"name": "pkg", "versions": {"1.0.0": "x"}}),
    ],
)
def test_a_registry_that_misbehaves_is_an_error_not_an_answer(response: httpx.Response) -> None:
    with respx.mock:
        respx.get(f"{NPM}/pkg").mock(return_value=response)
        with pytest.raises(RegistryError):
            lookup("pkg")


@pytest.mark.parametrize(
    "doc",
    [
        {"info": "x", "releases": {}},
        {"info": {"name": "pkg-name"}, "releases": []},
        {"info": {"name": "another"}, "releases": {}},
    ],
)
def test_a_pypi_document_of_the_wrong_shape_is_an_error(doc: dict[str, Any]) -> None:
    with pytest.raises(RegistryError):
        pypi(doc)


def test_a_network_failure_is_a_registry_error() -> None:
    with respx.mock:
        respx.get(f"{NPM}/pkg").mock(side_effect=httpx.ConnectError("no route"))
        with pytest.raises(RegistryError, match="no route"):
            lookup("pkg")


# ---------------------------------------------------------------- the host-side fetch (A8)


def fetch(url: str, **options: Any) -> bytes:
    return asyncio.run(Fetcher(frozenset({"a.example", "b.example"}), **options).get(url))


@pytest.mark.parametrize(
    "url",
    [
        "http://a.example/x",
        "https://evil.example/x",
        "https://a.example.evil.example/x",
        "https://a.example:8443/x",
        "https://user:pw@a.example/x",
        "file:///etc/passwd",
        "https://127.0.0.1/x",
        "not a url",
        "https://[half-bracketed/x",
        "https://a.example:port/x",
    ],
)
def test_only_https_to_an_allowlisted_host_is_asked(url: str) -> None:
    with respx.mock(assert_all_called=False) as router:
        with pytest.raises(FetchError, match="not allowed"):
            fetch(url)
        assert not router.calls


def test_no_credentials_cookies_or_environment_go_along(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    (tmp_path / ".netrc").write_text("machine a.example login alice password s3cret\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:s3cret@proxy.example:3128")
    with respx.mock:
        first = respx.get("https://a.example/1").respond(
            200, content=b"ok", headers={"set-cookie": "s=1"}
        )
        second = respx.get("https://a.example/2").respond(200, content=b"ok")
        fetcher = Fetcher(frozenset({"a.example"}))

        async def twice() -> None:
            await fetcher.get("https://a.example/1")
            await fetcher.get("https://a.example/2")

        asyncio.run(twice())
    for route in (first, second):
        headers = route.calls.last.request.headers
        assert "authorization" not in headers
        assert "cookie" not in headers
        assert "proxy-authorization" not in headers
        assert headers["user-agent"] == "mpilot"


def test_a_redirect_is_followed_only_to_an_allowlisted_host() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(302, headers={"location": "https://b.example/y"})
        respx.get("https://b.example/y").respond(200, content=b"there")
        assert fetch("https://a.example/x") == b"there"
    with respx.mock(assert_all_called=False) as router:
        router.get("https://a.example/x").respond(
            302, headers={"location": "https://evil.example/y"}
        )
        away = router.get("https://evil.example/y").respond(200, content=b"gotcha")
        with pytest.raises(FetchError, match="not allowed"):
            fetch("https://a.example/x")
        assert not away.called


def test_a_relative_redirect_stays_on_the_host() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(301, headers={"location": "/y"})
        respx.get("https://a.example/y").respond(200, content=b"moved")
        assert fetch("https://a.example/x") == b"moved"


def test_redirects_do_not_go_on_forever() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(302, headers={"location": "/x"})
        with pytest.raises(FetchError, match="redirect"):
            fetch("https://a.example/x")
    with respx.mock:
        respx.get("https://a.example/x").respond(302)
        with pytest.raises(FetchError, match="302"):
            fetch("https://a.example/x")


def test_the_size_cap_counts_what_is_unpacked() -> None:
    packed = gzip.compress(b"0" * 10_000)
    assert len(packed) < 1000
    with respx.mock:
        respx.get("https://a.example/x").respond(
            200, content=packed, headers={"content-encoding": "gzip"}
        )
        with pytest.raises(FetchError, match="larger than 1000"):
            fetch("https://a.example/x", max_bytes=1000)
    with respx.mock:
        respx.get("https://a.example/x").respond(200, content=b"x" * 1000)
        assert len(fetch("https://a.example/x", max_bytes=1000)) == 1000


def test_a_slow_answer_is_given_up_on() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    with respx.mock:
        respx.get("https://a.example/x").mock(side_effect=slow)
        with pytest.raises(FetchError, match="timed out"):
            fetch("https://a.example/x", timeout_s=0.1)


def test_not_found_is_its_own_error() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(404)
        with pytest.raises(NotFoundError):
            fetch("https://a.example/x")


def test_get_json_parses_off_the_event_loop() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(200, content=json.dumps({"a": 1}).encode())
        assert asyncio.run(Fetcher(frozenset({"a.example"})).get_json("https://a.example/x")) == {
            "a": 1
        }


# ---------------------------------------------------------------- the real registries


@pytest.mark.network
def test_the_real_npm_registry_has_the_shape_these_tests_assume() -> None:
    info = lookup("left-pad")  # published once, deprecated, never changing
    assert info.latest_stable == "1.3.0"
    assert info.versions[0] == "0.0.0"
    assert "1.3.0" in info.deprecated
    assert info.license_spdx == "WTFPL"
    assert info.published_at["1.3.0"].year == 2018
    scoped = lookup("@types/node")
    assert len(scoped.versions) > 100
    assert scoped.latest_stable is not None
    with pytest.raises(UnknownPackageError):
        lookup("mpilot-no-such-package-7f3a9c")


@pytest.mark.network
def test_the_real_pypi_has_the_shape_these_tests_assume() -> None:
    info = lookup("six", Ecosystem.PYTHON)
    assert info.latest_stable is not None
    assert info.versions.index("1.9.0") < info.versions.index("1.16.0")
    assert info.license_spdx == "MIT"
    assert info.published_at["1.16.0"].year == 2021
    with pytest.raises(UnknownPackageError):
        lookup("mpilot-no-such-package-7f3a9c", Ecosystem.PYTHON)


def test_a_proxy_in_the_environment_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `respx`, which would answer before a proxy came into it: a proxy listening here
    must hear nothing, and the unresolvable host fails on its own."""
    heard: list[bytes] = []

    async def scenario() -> None:
        async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            heard.append(await reader.read(64))
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("ALL_PROXY", f"http://127.0.0.1:{port}")
        try:
            with pytest.raises(FetchError):
                await Fetcher(frozenset({"a.invalid"}), timeout_s=10).get("https://a.invalid/x")
        finally:
            server.close()

    asyncio.run(scenario())
    assert heard == []


def test_a_cookie_set_by_a_redirect_is_not_sent_on() -> None:
    with respx.mock:
        respx.get("https://a.example/x").respond(
            302, headers={"location": "/y", "set-cookie": "session=1"}
        )
        after = respx.get("https://a.example/y").respond(200, content=b"ok")
        assert fetch("https://a.example/x") == b"ok"
    assert "cookie" not in after.calls.last.request.headers


def test_a_publish_time_without_a_timezone_is_dropped() -> None:
    doc = npm_doc(versions={"1.2.0": {}})
    doc["time"] = {"1.2.0": "2024-01-01T10:00:00"}
    assert npm(doc).published_at == {}
