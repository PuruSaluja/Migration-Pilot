"""npm and PyPI package metadata (SPEC FR-1, §11.4, A8), over the host fetch allowlist.

The registries' answers are untrusted: a document of the wrong shape, or for another package,
is a `RegistryError`, never a partial answer. A package that does not exist, or has nothing
installable, is an `UnknownPackageError` (exit 2).

`latest_stable` is the version a goal without a target resolves to: npm's `latest` tag (the
publisher may keep a newer major under `next`), or the highest version that is neither a
prerelease nor yanked. A deprecated or yanked version is passed over while another stable one
exists (yanked ones always: pip does not install them by itself).

A license is reported only as an SPDX identifier the registry itself makes clear; anything
else is None, which §11.4 treats as unknown. Nothing is guessed ("BSD" names no license).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, Final

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from mpilot.core.errors import InputError, MpilotError
from mpilot.knowledge.base import RegistryInfo
from mpilot.knowledge.fetch import Fetcher, FetchError, NotFoundError
from mpilot.models.domain import Ecosystem

NPM_URL: Final = "https://registry.npmjs.org"
PYPI_URL: Final = "https://pypi.org/pypi"
REGISTRY_HOSTS: Final = frozenset({"registry.npmjs.org", "pypi.org"})

_NPM_NAME = re.compile(r"(?:@[A-Za-z0-9~-][A-Za-z0-9._~-]*/)?[A-Za-z0-9~-][A-Za-z0-9._~-]*")
_PYPI_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_MAX_NAME: Final = 214
_SEMVER = re.compile(
    r"(\d{1,20})\.(\d{1,20})\.(\d{1,20})"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+[0-9A-Za-z.-]+)?"
)
_SPDX = re.compile(r"\(?[A-Za-z0-9.+-]+(?: (?:OR|AND|WITH) [A-Za-z0-9.+-]+)*\)?")
_MAX_LICENSE: Final = 100
_NOT_A_LICENSE: Final = frozenset({"UNLICENSED", "UNKNOWN", "NONE", "OTHER", "PROPRIETARY"})
#: PyPI's free-text `license` field, taken only when it is one of these.
_PYPI_LICENSES: Final[Mapping[str, str]] = {
    "mit": "MIT",
    "mit license": "MIT",
    "apache-2.0": "Apache-2.0",
    "apache 2.0": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "bsd-2-clause": "BSD-2-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "isc": "ISC",
    "mpl-2.0": "MPL-2.0",
    "gpl-2.0-only": "GPL-2.0-only",
    "gpl-2.0-or-later": "GPL-2.0-or-later",
    "gpl-3.0-only": "GPL-3.0-only",
    "gpl-3.0-or-later": "GPL-3.0-or-later",
    "lgpl-2.1-only": "LGPL-2.1-only",
    "lgpl-3.0-only": "LGPL-3.0-only",
    "agpl-3.0-only": "AGPL-3.0-only",
    "psf-2.0": "PSF-2.0",
    "unlicense": "Unlicense",
}
#: Trove classifiers that name one license; the version-less ones (BSD, GPL) are left out.
_CLASSIFIERS: Final[Mapping[str, str]] = {
    "License :: OSI Approved :: MIT License": "MIT",
    "License :: OSI Approved :: Apache Software License": "Apache-2.0",
    "License :: OSI Approved :: ISC License (ISCL)": "ISC",
    "License :: OSI Approved :: Mozilla Public License 2.0 (MPL 2.0)": "MPL-2.0",
    "License :: OSI Approved :: GNU General Public License v2 (GPLv2)": "GPL-2.0-only",
    "License :: OSI Approved :: GNU General Public License v2 or later (GPLv2+)": (
        "GPL-2.0-or-later"
    ),
    "License :: OSI Approved :: GNU General Public License v3 (GPLv3)": "GPL-3.0-only",
    "License :: OSI Approved :: GNU General Public License v3 or later (GPLv3+)": (
        "GPL-3.0-or-later"
    ),
    "License :: OSI Approved :: GNU Affero General Public License v3": "AGPL-3.0-only",
    "License :: OSI Approved :: Python Software Foundation License": "PSF-2.0",
    "License :: OSI Approved :: The Unlicense (Unlicense)": "Unlicense",
}


class RegistryError(MpilotError):
    """The registry did not answer as a registry does."""


class UnknownPackageError(InputError):
    """No such package, or nothing of it can be installed (exit 2)."""


def _semver_key(match: re.Match[str]) -> tuple[Any, ...]:
    """SemVer 2.0 precedence: a prerelease comes before its release; its identifiers compare
    one by one, numbers below words."""
    major, minor, patch, pre = match.groups()
    parts = tuple(
        (0, int(p), "") if p.isdigit() else (1, 0, p) for p in (pre.split(".") if pre else ())
    )
    return (int(major), int(minor), int(patch), pre is None, parts)


def _object(value: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise RegistryError(f"{what} is not an object")
    return value


def _time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _spdx(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > _MAX_LICENSE:
        return None
    if value.upper() in _NOT_A_LICENSE or not _SPDX.fullmatch(value):
        return None
    return value


def _npm_license(version: Mapping[str, Any], document: Mapping[str, Any]) -> str | None:
    for source in (version, document):
        value = source.get("license")
        listed = source.get("licenses")  # the old shape
        if value is None and isinstance(listed, list) and len(listed) == 1:
            value = listed[0]
        if isinstance(value, dict):
            value = value.get("type")
        if value is not None or listed:
            return _spdx(value)
    return None


def _pypi_license(info: Mapping[str, Any]) -> str | None:
    if expression := _spdx(info.get("license_expression")):
        return expression
    text = info.get("license")
    if isinstance(text, str) and (known := _PYPI_LICENSES.get(text.strip().lower())):
        return known
    listed = info.get("classifiers")
    licenses = {
        str(c) for c in (listed if isinstance(listed, list) else []) if str(c).startswith("License")
    }
    if len(licenses) == 1:
        return _CLASSIFIERS.get(next(iter(licenses)))
    return None


def _latest(
    stable: Iterable[str], passed_over: frozenset[str], tagged: str | None = None
) -> str | None:
    """`tagged` if it is a stable version not passed over, else the highest such; when every
    stable version is passed over, `tagged` or the highest one."""
    ordered = list(stable)
    good = [v for v in ordered if v not in passed_over]
    for pool in (good, ordered):
        if pool:
            return tagged if tagged in pool else pool[-1]
    return None


class HttpRegistryClient:
    """`RegistryClient` over the two registries."""

    def __init__(self, fetcher: Fetcher | None = None) -> None:
        self._fetcher = fetcher or Fetcher(REGISTRY_HOSTS)

    async def lookup(self, package: str, ecosystem: Ecosystem) -> RegistryInfo:
        if ecosystem is Ecosystem.NODE:
            if len(package) > _MAX_NAME or not _NPM_NAME.fullmatch(package):
                raise UnknownPackageError(f"{package!r} is not an npm package name")
            url = f"{NPM_URL}/{package.replace('/', '%2F')}"
            return _npm(package, await self._document(url, package))
        if ecosystem is Ecosystem.PYTHON:
            if len(package) > _MAX_NAME or not _PYPI_NAME.fullmatch(package):
                raise UnknownPackageError(f"{package!r} is not a PyPI project name")
            name = canonicalize_name(package)
            return _pypi(name, await self._document(f"{PYPI_URL}/{name}/json", package))
        raise InputError(f"{ecosystem.value} packages are not supported yet")

    async def _document(self, url: str, package: str) -> Mapping[str, Any]:
        try:
            document = await self._fetcher.get_json(url)
        except NotFoundError:
            raise UnknownPackageError(f"package {package!r} does not exist") from None
        except FetchError as exc:
            raise RegistryError(f"looking up {package!r}: {exc}") from exc
        return _object(document, f"the answer for {package!r}")


def _npm(package: str, document: Mapping[str, Any]) -> RegistryInfo:
    if document.get("name") != package:
        raise RegistryError(f"asked for {package!r}, got {document.get('name')!r}")
    listed = _object(document.get("versions", {}), "versions")
    found = [(m, v) for v in listed if (m := _SEMVER.fullmatch(v))]
    if not found:
        raise UnknownPackageError(f"package {package!r} has no published version")
    found.sort(key=lambda pair: _semver_key(pair[0]))
    versions = tuple(v for _, v in found)
    metas = {v: _object(listed[v], f"version {v}") for v in versions}
    deprecated = frozenset(v for v, meta in metas.items() if meta.get("deprecated"))
    tags = document.get("dist-tags")
    tagged = tags.get("latest") if isinstance(tags, dict) else None
    stable = [v for m, v in found if m[4] is None]
    latest = _latest(stable, deprecated, tagged if isinstance(tagged, str) else None)
    times = document.get("time")
    times = times if isinstance(times, dict) else {}
    meta = metas[latest] if latest is not None else {}
    peers = meta.get("peerDependencies")
    return RegistryInfo(
        package=package,
        ecosystem=Ecosystem.NODE,
        versions=versions,
        latest_stable=latest,
        deprecated=deprecated,
        license_spdx=_npm_license(meta, document),
        published_at={v: at for v in versions if (at := _time(times.get(v)))},
        peer_deps={
            k: v
            for k, v in (peers if isinstance(peers, dict) else {}).items()
            if isinstance(v, str)
        },
    )


def _pypi(name: str, document: Mapping[str, Any]) -> RegistryInfo:
    info = _object(document.get("info"), "info")
    if canonicalize_name(str(info.get("name", ""))) != name:
        raise RegistryError(f"asked for {name!r}, got {info.get('name')!r}")
    releases = _object(document.get("releases"), "releases")
    found: list[tuple[Version, str, list[dict[str, Any]]]] = []
    for text, files in releases.items():
        try:
            version = Version(text)
        except InvalidVersion:
            continue  # pip will not install it
        uploaded = [f for f in files if isinstance(f, dict)] if isinstance(files, list) else []
        if uploaded:
            found.append((version, text, uploaded))
    if not found:
        raise UnknownPackageError(f"project {name!r} has no release with a file")
    found.sort(key=lambda entry: entry[0])
    yanked = frozenset(text for _, text, files in found if all(f.get("yanked") for f in files))
    stable = [text for version, text, _ in found if not version.is_prerelease]
    latest = _latest(stable, yanked)
    published = {
        text: min(times)
        for _, text, files in found
        if (times := [at for f in files if (at := _time(f.get("upload_time_iso_8601")))])
    }
    return RegistryInfo(
        package=name,
        ecosystem=Ecosystem.PYTHON,
        versions=tuple(text for _, text, _ in found),
        latest_stable=None if latest in yanked else latest,
        yanked=yanked,
        license_spdx=_pypi_license(info),
        published_at=published,
    )
