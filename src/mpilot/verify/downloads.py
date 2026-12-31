"""Packages whose install script downloads something (SPEC §9.3, P2-22e).

The install has no network, so such a script fails. A file that Node loads first
(`node_downloads.js`) notes which package asked for which address, and the result names it. If the
owner allows that package (`sandbox.allow_downloads`), mpilot downloads the file itself, in a fetch
with a program of its own (`node_get.js`), and the install runs again with it. The script never
has a network.

The notes come from inside the sandbox: a package can write any name and any address there. So
an address is a way to send something out, once the owner allows any package. `may_be_downloaded`
keeps that narrow (a release file on GitHub or a package on npm, nothing after a `?`), and so do
`MAX_FILES` and `MAX_ROUNDS`.
"""

from __future__ import annotations

import json
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mpilot.config import NPM_NAME
from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.models.domain import Ecosystem
from mpilot.sandbox.base import FetchResult, Sandbox
from mpilot.sandbox.cache import CACHE_MOUNT
from mpilot.verify.fetch_node import NPM_HOSTS

#: A script can ask for one file after another; each round is a whole install.
MAX_ROUNDS: Final = 4
MAX_FILES: Final = 20
MAX_BYTES: Final = 500 * 1024 * 1024  # of one file
MAX_TOTAL_BYTES: Final = 1024 * 1024 * 1024  # of all files of one round
_MAX_CLEAN: Final = 50_000  # one argument of a command can have 128 KB
_MAX_URL: Final = 400
_FETCH_TIMEOUT_S: Final = 20 * 60

_HOOK: Final = (Path(__file__).parent / "node_downloads.js").read_text(encoding="utf-8")
_NODE: Final = ("/usr/local/bin/node",)
_GET: Final = (Path(__file__).parent / "node_get.js").read_text(encoding="utf-8")
_FILES: Final = f"{CACHE_MOUNT}/mpilot-downloads"
_LIST: Final = "downloads.json"
_OURS: Final = "/tmp/mpilot-downloads"  # noqa: S108  (in the sandbox)
_ASKED: Final = f"{_OURS}/asked"

#: Where GitHub sends who asks for a release file.
_RELEASE_HOSTS: Final = frozenset(
    {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
)
_PART: Final = r"(?!\.{1,2}(?:/|$))[\w.@+~-]+"
_DOWNLOADABLE: Final = re.compile(
    rf"https://github\.com/{_PART}/{_PART}/releases/download/(?:{_PART}/){{1,3}}{_PART}"
    rf"|https://registry\.(?:npmjs\.org|yarnpkg\.com)/(?:@{_PART}/)?{_PART}/-/[\w.@+~-]+\.tgz",
    re.ASCII,
)


class Asked(BaseModel):
    """One line of the notes."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(max_length=214)
    version: str = Field(default="", max_length=100)
    method: str = Field(max_length=20)
    url: str = Field(max_length=2000)


class _Got(BaseModel):
    status: int = 0
    type: str = Field(default="", max_length=200)
    sha256: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    error: str = ""


@dataclass(frozen=True)
class Given:
    """The files there are, by address, and why others could not be downloaded."""

    files: Mapping[str, Mapping[str, Any]]
    failed: Mapping[str, str]
    seconds: float = 0.0  # what downloading took


NOTHING: Final = Given({}, {})


def applies(detection: EnvDetection) -> bool:
    """Only scripts that run in Node can be helped, or named here."""
    return detection.profile.language is Ecosystem.NODE


def before(given: Given) -> str:
    """Shell code in front of the install command."""
    return (
        f"{{ mkdir -p {_OURS} && printf %s {shlex.quote(_HOOK)} > {_OURS}/hook.js && "
        f": > {_ASKED} && "
        f'export NODE_OPTIONS="${{NODE_OPTIONS:+$NODE_OPTIONS }}--require {_OURS}/hook.js" '
        f"MPILOT_ASKED={_ASKED} MPILOT_FILES={_FILES} "
        f"MPILOT_GIVEN={shlex.quote(json.dumps(given.files))}; }} || "
        '{ echo "[mpilot] the install could not be prepared" >&2; exit 1; }; '
    )


async def asked(sb: Sandbox) -> list[Asked]:
    """What the last install asked for and did not get, each once. Lines that are not ours are
    left out."""
    read = await sb.exec(["sh", "-c", f"head -c 30000 {_ASKED}"], timeout_s=30)
    found: dict[Asked, None] = {}
    for line in read.stdout_tail.splitlines():
        try:
            one = Asked.model_validate_json(line)
        except ValidationError:
            continue
        found[one] = None
    return list(found)


def may_be_downloaded(one: Asked) -> bool:
    return (
        one.method == "GET"
        and len(one.url) <= _MAX_URL
        and _DOWNLOADABLE.fullmatch(one.url) is not None
    )


def wanted(notes: Iterable[Asked], allowed: frozenset[str], given: Given) -> dict[str, list[str]]:
    """The addresses to download now, each with the allowed packages that asked for it."""
    room = MAX_FILES - len(given.files) - len(given.failed)
    found: dict[str, list[str]] = {}
    for one in notes:
        if one.name not in allowed or not may_be_downloaded(one) or one.url in given.failed:
            continue
        if one.url in found or len(found) < room:
            found.setdefault(one.url, []).append(one.name)
    return {url: sorted(set(names)) for url, names in found.items()}


async def download(sb: Sandbox, urls: Mapping[str, Sequence[str]], given: Given) -> Given:
    """`given` with these files too."""
    hosts = NPM_HOSTS | _RELEASE_HOSTS
    order = {
        "urls": list(urls),
        "hosts": sorted(hosts),
        "folder": _FILES,
        "list": _LIST,
        "maxBytes": MAX_BYTES,
        "maxTotal": MAX_TOTAL_BYTES,
    }
    got = await sb.fetch(
        (*_NODE, "-e", _GET, "--", json.dumps(order)),
        files=dict[str, FileBlob](),
        hosts=hosts,
        take=[_LIST],
        timeout_s=_FETCH_TIMEOUT_S,
    )
    return _merged(got, urls, given)


def _merged(got: FetchResult, urls: Mapping[str, Sequence[str]], given: Given) -> Given:
    listed: Any = {}
    if got.result.exit_code == 0 and _LIST in got.files:
        listed = json.loads(got.files[_LIST])
    files, failed = dict(given.files), dict(given.failed)
    for url, names in urls.items():
        try:
            one = _Got.model_validate(listed.get(url, {"error": "the download did not finish"}))
        except ValidationError:
            one = _Got(error="the answer makes no sense")
        if one.error or not one.sha256:
            failed[url] = one.error or "nothing came"
            continue
        known = files.get(url, {}).get("packages", [])
        files[url] = {
            "status": one.status,
            "type": one.type,
            "sha256": one.sha256,
            "packages": sorted({*known, *names}),
        }
    return Given(files, failed, given.seconds + got.result.duration_s)


def clean(paths: Iterable[str]) -> str | None:
    """Shell code that has the next install start over, and so run the scripts again: a package
    manager skips what it has installed. `paths` are the repository's own files, which stay.
    None if it cannot start over: the repository has its own packages in `node_modules`, or
    yarn's record of what is installed."""
    paths = list(paths)
    theirs = set()
    for path in paths:
        parts = path.split("/")
        if "node_modules" in parts:
            theirs.add("/".join(parts[: parts.index("node_modules") + 1]))
    state = (".yarn/install-state.gz", ".yarn/build-state.yml")
    if "node_modules" in theirs or any(name in paths for name in state):
        return None
    # `-path` takes a pattern.
    names = [re.sub(r"([][*?\\])", r"\\\1", f"./{name}") for name in sorted(theirs)]
    spared = " -o ".join(f"-path {shlex.quote(name)}" for name in names)
    spare = f"\\( {spared} \\) -prune -o " if spared else ""
    unplugged = any(path.startswith(".yarn/unplugged/") for path in paths)
    made = state if unplugged else (*state, ".yarn/unplugged")
    code = f"find . {spare}-name node_modules -prune -exec rm -rf {{}} + ; "
    code += f"rm -rf {' '.join(made)}; "
    return code if len(code.encode()) < _MAX_CLEAN else None


def notes_on(
    left: Sequence[Asked], allowed: frozenset[str], given: Given, stopped: str
) -> list[str]:
    """What to tell the owner about the downloads that did not happen. `stopped`: why an allowed
    package did not get its file."""
    packages: dict[str, list[Asked]] = {}
    for one in left:
        packages.setdefault(_plain(f"{one.name or '?'}@{one.version or '?'}"), []).append(one)
    notes = []
    for package, asks in list(packages.items())[:10]:
        places = ", ".join(_plain(one.url) for one in asks[:3])
        text = f"{package} wants to download while it installs, which has no network: {places}"
        errors = [given.failed[one.url] for one in asks if one.url in given.failed]
        if errors:
            text += f" (mpilot tried: {_plain(errors[0])})"
        elif not any(may_be_downloaded(one) for one in asks):
            text += " (not a GitHub release file or an npm package, so it cannot be allowed)"
        elif asks[0].name in allowed:
            text += f" (allowed, but {stopped})"
        elif re.fullmatch(NPM_NAME, asks[0].name):
            text += f"; to allow it, add {json.dumps(asks[0].name)} to sandbox.allow_downloads"
        notes.append(text)
    return notes


def _plain(text: str) -> str:
    return re.sub(r"[^\x20-\x7e]", "?", text)[:200]
