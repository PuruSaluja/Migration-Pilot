"""The fetch of yarn 2 to 4 ("berry", SPEC §9.3). `fetch_node.py` has that of yarn 1.

A repository commits its own yarn (`yarnPath`) and plugins. Neither runs in the fetch: the images
have the last yarn of each major version on npm (`/opt/yarn-berry`), and the one of the
repository's major installs a clean copy, through `_GUARD`, with settings that say only which
packages to get and from where.

What it leaves for the install is not yarn's cache, whose format and checksums change between
versions of yarn, but what the registry answered (`yarn_answers.js`). The repository's own yarn
then installs in the work container with those answers instead of a network, and makes its cache
and its lockfile itself, so the fetch takes no lockfile back.

It must therefore not ask for anything ours did not. That was tried with 3.2.4, 3.6.4, 4.0.2, 4.5.3
and 4.9.2. Yarn 3.0 and 3.1 also want the packages for all other systems, which the last yarn 3
does not get; the install then names one. Yarn 4.15 and later leave out what is less than a day
old, so ours is told not to for an older one.

Many repositories commit no yarn: corepack downloads the one `packageManager` names. Ours cannot
stand in for it. Tried: 4.19 refuses the lockfiles of 4.0 to 4.12, and writes lockfiles and
settings that those refuse; 3.8 refuses that of 3.2. So the fetch also gets that very release from
npm, checked against the hash in `yarn_releases.json`, and the `yarn` of the image
(`images/node/yarn.js`) starts it from the cache. If the one asked for is not in our list, the
nearest one of the same major version takes its place, and is named.

The guard does not reach into worker threads. Yarn 4 is told to start none (`taskPoolMode`), and
yarn 2 has none. Yarn 3 always unpacks in them; they run a text inside yarn itself that loads only
what Node has built in and starts nothing. Look at that again when the images get a new yarn 3.
"""

from __future__ import annotations

import json
import posixpath
import re
import secrets
import shlex
from collections.abc import Iterator, Mapping, Set
from pathlib import Path
from typing import Any, Final, NamedTuple

from mpilot.core.yaml_text import BoundedLoader, UnusableYamlError, read_yaml
from mpilot.detect.env import EnvDetection
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_MOUNT
from mpilot.verify.fetch import MAX_FILE_BYTES, FetchPlan, copy_files, is_archive
from mpilot.verify.fetch_node import (
    _COPY_FAILED,
    _GUARD,
    _NODE,
    _START,
    NPM_HOSTS,
    _add,
    _from_git,
    _json,
)

LOCK: Final = "yarn.lock"
SETTINGS: Final = ".yarnrc.yml"
_ANSWERS: Final = (Path(__file__).parent / "yarn_answers.js").read_text(encoding="utf-8")
_CACHE: Final = f"{CACHE_MOUNT}/yarn-berry"
#: Yarn's own folders in the fetch: on the disk, and gone with the clean copy.
_OWN: Final = "/workspace/.mpilot-yarn"
_ENV: Final = (
    "MPILOT_KEEP=1",
    f"MPILOT_CACHE={_CACHE}",
    f"YARN_CACHE_FOLDER={_OWN}/cache",
    f"YARN_GLOBAL_FOLDER={_OWN}/global",
    "YARN_ENABLE_GLOBAL_CACHE=false",
    "YARN_ENABLE_MIRROR=false",
    "YARN_ENABLE_SCRIPTS=false",
    "YARN_ENABLE_TELEMETRY=false",
    "YARN_ENABLE_IMMUTABLE_INSTALLS=false",
    "YARN_CHECKSUM_BEHAVIOR=ignore",  # the install checks them, with the version that made them
    "YARN_HTTP_TIMEOUT=3600000",  # it gets an answer when all of it is there: see `IDLE_MS`
    "YARN_NODE_LINKER=pnp",  # unpacks the least
)
#: The yarn of a repository that does not commit one: a file for each name `_asked` gives.
_RELEASES: Final = f"{_CACHE}/mpilot-releases"
_PINNED: Final[Mapping[str, str]] = json.loads(
    (Path(__file__).parent / "yarn_releases.json").read_text(encoding="utf-8")
)
_GET: Final = (Path(__file__).parent / "node_get.js").read_text(encoding="utf-8")
_TAKE_OUT: Final = (Path(__file__).parent / "yarn_release.js").read_text(encoding="utf-8")
#: Gets that yarn, then goes on with the command after its four arguments.
_GET_RELEASE: Final = (
    'node -e "$1" -- "$3" && node -e "$2" -- "$4" && shift 4 && exec "$@"',
    "get-yarn",
)
_MAX_RELEASE_BYTES: Final = 20 * 1024 * 1024
#: A release that writes each version of the lockfile. (3.0 writes 4 too, but does not run on the
#: Node of the images.)
_WITH_LOCK: Final[Mapping[int, str]] = {
    **{4: "2.4.2", 5: "3.1.1", 6: "3.8.7", 7: "4.0.0-rc.45", 8: "4.13.0", 9: "4.14.1"},
}
#: Yarn 4.0 wrote version 8 too, but its checksums have no `10c0/` in front, which later ones add.
_BEFORE_4_1: Final = "4.0.2"
_PLAIN_CHECKSUM: Final = re.compile(r"^  checksum: [0-9a-f]+$", re.MULTILINE)
_NO_NAME: Final = "default"
_FETCH: Final = ("/usr/bin/env",)
_YARN: Final = (*_NODE, _GUARD + _ANSWERS + _START, "--")

#: Yarn 4 keeps its cache in the home folder, that is in memory, and `.pnp.cjs` runs packages from
#: there after the install. No commit takes anything from a folder called `node_modules`, and yarn
#: clears out only those of the projects. Each version refuses variables it does not know: all know
#: these.
_BEFORE: Final = (
    "{ mpilot_yarn=$(mktemp -d) && trap 'rm -rf \"$mpilot_yarn\"' EXIT && "
    f'printf %s {shlex.quote(_ANSWERS)} > "$mpilot_yarn/answers.js" && '
    'export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--require $mpilot_yarn/answers.js" '
    f"MPILOT_CACHE={_CACHE} "
    'YARN_GLOBAL_FOLDER="$PWD/.mpilot-yarn/node_modules" YARN_ENABLE_MIRROR=false; } '
    f"|| {_COPY_FAILED}"
)

#: What `.yarnrc.yml` may say in the fetch, for every version and from yarn 3 and 4 on.
_KEYS: Final[Mapping[int, Set[str]]] = {
    2: frozenset({"defaultProtocol", "enableTransparentWorkspaces", "packageExtensions"}),
    3: frozenset({"supportedArchitectures"}),
    4: frozenset(
        {"catalog", "catalogs", "enableHardenedMode", "npmMinimalAgeGate", "npmPreapprovedPackages"}
    ),
}
_REGISTRY: Final = "npmRegistryServer"
_WAIT: Final = "npmMinimalAgeGate"
#: Options that change what yarn asks for, and those that do not.
_ASKS_MORE: Final = frozenset({"--check-resolutions", "--refresh-lockfile"})
_IGNORED: Final = frozenset(
    {"--immutable", "--immutable-cache", "--check-cache", "--inline-builds", "--json"}
    | {"--no-immutable", "--skip-builds", "--mode=skip-build"}
)

_VERSION: Final = re.compile(r"yarn[-@](\d{1,3})\.(\d{1,3})\.\d")
#: Keep in step with `images/node/yarn.js`.
_ASKED: Final = re.compile(r"yarn@((\d{1,3})(?:\.[0-9A-Za-z-]{1,40}){0,8})(?:\+|\Z)", re.ASCII)
_LOCK_VERSION: Final = re.compile(r"^__metadata:\n(?: +\w+: \S+\n)*? +version: (\d{1,3})$", re.M)
#: Yarn writes the commit it got after the `#`.
_GIT_IN_LOCK: Final = re.compile(r'^ +resolution: "(@?[^@"\s]+)@[^"\n]*#commit=', re.MULTILINE)
_GIT_URL: Final = re.compile(r"(?:git@|(?:git\+)?(?:https?|ssh)://)[^#]*\.git(?:#|$)")


class _Texts(BoundedLoader):
    """Yarn takes every value for text: `5.10` in a catalog is not the number 5.1."""

    yaml_implicit_resolvers = {  # noqa: RUF012  (PyYAML's own name for it)
        "<": [("tag:yaml.org,2002:merge", re.compile("<<$"))],
    }


class _Version(NamedTuple):
    major: int
    minor: int | None  # not known


def plan_yarn_fetch(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None if that is not yarn's, 2 or later."""
    node = detection.node
    if detection.profile.package_manager != "yarn" or not node or node.yarn_flavor != "berry":
        return None
    notes = []
    raw = _read_settings(tree)
    release = _release(tree, raw)
    version = _numbers(release.version) if release else _version(tree, raw)
    options = _read_command(cmd)
    if options is None:
        notes.append("install_cmd is not a plain yarn install: fetched for `yarn install`")
    if release is None and "yarnPath" not in raw:
        notes.append("packageManager names yarn 1, but the rest is for yarn 2 or later")
    if release and release.version.startswith("3.0."):
        notes.append("yarn 3.0 does not run on Node 18 and later; 3.1 does")
    settings = _clean_settings(raw, version.major)
    env = [*_ENV]
    if version.major == 4:
        env.append("YARN_TASK_POOL_MODE=async")
        waits = version.minor is not None and version.minor >= 15
        if not waits and _WAIT not in settings:
            env.append("YARN_NPM_MINIMAL_AGE_GATE=0")
    asks_more = [o for o in options or [] if o in _ASKS_MORE]  # yarn 4 has them
    skip = "--skip-builds" if version.major == 2 else "--mode=skip-build"

    names = {"package.json", LOCK}
    files = copy_files(
        tree,
        lambda path, name: name in names or name.endswith((".patch", ".diff")) or is_archive(name),
    )
    _add(files, SETTINGS, json.dumps(settings).encode() if settings else b"")
    # Each fetch has answers of its own: another run can fetch between this one and its install.
    answers = f"MPILOT_ANSWERS={secrets.token_hex(8)}"
    before = f"{_BEFORE}export {answers}; "
    if update_lock:
        before += "export YARN_ENABLE_IMMUTABLE_INSTALLS=false; "
    return FetchPlan(
        argv=(
            *(_get(release) if release else ()),
            *(*_FETCH, answers, *env, *_YARN),
            *(f"/opt/yarn-berry/{version.major}.js", "install", *asks_more, skip),
        ),
        files=files,
        hosts=NPM_HOSTS,
        take=(),
        before=before,
        from_git=lambda: _git_packages(tree),
        notes=tuple(notes),
        always=(release.note,) if release and release.note else (),
    )


def _read_command(cmd: str) -> list[str] | None:
    """The options of `yarn install`, or None for a command that does something else or more."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    if words[:1] != ["yarn"]:
        return None
    options = words[2:] if words[1:2] == ["install"] else words[1:]
    return options if set(options) <= _ASKS_MORE | _IGNORED else None


def _read_settings(tree: TreeReader) -> Mapping[str, Any]:
    try:
        value = read_yaml(tree.read_text(SETTINGS) or "", _Texts)
    except UnusableYamlError:
        return {}  # yarn says what is wrong with it, in the install
    return value if isinstance(value, dict) else {}


class _Release(NamedTuple):
    name: str  # of its file in `_RELEASES`
    version: str  # one of `_PINNED`
    note: str | None  # if it is not the one asked for


def _asked(tree: TreeReader, settings: Mapping[str, Any]) -> str | None:
    """The version corepack would download, `_NO_NAME` if nothing says which; None for a
    repository with a yarn of its own. `images/node/yarn.js` has to come to the same."""
    if "yarnPath" in settings:
        return None
    field = _json(tree, "package.json").get("packageManager")
    match = _ASKED.match(field) if isinstance(field, str) else None
    if match is None:
        return _NO_NAME
    return match[1] if int(match[2]) >= 2 else None


def _release(tree: TreeReader, settings: Mapping[str, Any]) -> _Release | None:
    """What stands for the yarn corepack would download."""
    asked = _asked(tree, settings)
    if asked is None:
        return None
    if asked in _PINNED:
        return _Release(asked, asked, None)
    if asked == _NO_NAME:
        text = (tree.read_bytes(LOCK, MAX_FILE_BYTES) or b"").decode(errors="replace")
        lock = _LOCK_VERSION.search(text[:4096])
        made_by = int(lock[1]) if lock else 99
        version = _WITH_LOCK.get(made_by) or _finals()[-1]
        if made_by == 8 and _PLAIN_CHECKSUM.search(text):
            version = _BEFORE_4_1
        note = f"the repository does not say which yarn it uses: {version} was used"
        return _Release(asked, version, note)
    version = _nearest(asked)
    return _Release(asked, version, f"yarn {asked} is not one we know: {version} was used")


def _finals() -> list[str]:
    return sorted((v for v in _PINNED if "-" not in v), key=_order)


def _order(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version.partition("-")[0])[:3])


def _nearest(asked: str) -> str:
    """The last release before `asked` in its major version, or the first after it. For one that
    does not say all of it (`4`, `4.5`), the last that fits."""
    numbers = _order(asked)
    same = [v for v in _finals() if _order(v)[0] == numbers[0]] or _finals()
    before = [v for v in same if _order(v)[: len(numbers)] <= numbers]
    return before[-1] if before else same[0]


def _numbers(version: str) -> _Version:
    major, minor, *_ = _order(version)
    return _Version(major, minor)


def _get(release: _Release) -> tuple[str, ...]:
    url = f"https://registry.npmjs.org/@yarnpkg/cli-dist/-/cli-dist-{release.version}.tgz"
    place = {"folder": _RELEASES, "list": "/tmp/mpilot-yarn.json"}  # noqa: S108
    limits = {"maxBytes": _MAX_RELEASE_BYTES, "maxTotal": _MAX_RELEASE_BYTES}
    order = {**place, **limits, "urls": [url], "hosts": ["registry.npmjs.org"]}
    take = {**place, "url": url, "name": release.name, "integrity": _PINNED[release.version]}
    texts = (_GET, _TAKE_OUT, json.dumps(order), json.dumps(take))
    return ("/bin/sh", "-c", *_GET_RELEASE, *texts)


def _version(tree: TreeReader, settings: Mapping[str, Any]) -> _Version:
    """Of the repository's yarn, one of 2, 3 and 4."""
    named = posixpath.basename(str(settings.get("yarnPath", "")))
    field = str(_json(tree, "package.json").get("packageManager", ""))
    for text in (named, field):
        match = _VERSION.match(text)
        if match:
            major, minor = int(match[1]), int(match[2])
            return _Version(major, minor) if 2 <= major <= 4 else _Version(4, None)
    lock = _LOCK_VERSION.search((tree.read_text(LOCK) or "")[:4096])
    made_by = int(lock[1]) if lock else 8
    if made_by > 6:
        return _Version(4, 15 if made_by > 9 else None)
    return _Version(3 if made_by > 4 else 2, None)


def _clean_settings(raw: Mapping[str, Any], major: int) -> dict[str, Any]:
    known = {key for since, keys in _KEYS.items() if since <= major for key in keys}
    kept = {key: value for key, value in raw.items() if key in known}
    if _is_plain(raw.get(_REGISTRY)):
        kept[_REGISTRY] = raw[_REGISTRY]
    scopes = raw.get("npmScopes")
    wanted = (_REGISTRY, _WAIT) if major == 4 else (_REGISTRY,)
    clean = {
        scope: {key: about[key] for key in wanted if _is_plain(about.get(key))}
        for scope, about in (scopes.items() if isinstance(scopes, dict) else ())
        if isinstance(about, dict)
    }
    if any(clean.values()):
        kept["npmScopes"] = {scope: about for scope, about in clean.items() if about}
    return kept


def _is_plain(value: Any) -> bool:
    """Without a variable: the fetch has none of them."""
    return isinstance(value, str) and "${" not in value


def _git_packages(tree: TreeReader) -> Iterator[str]:
    yield from _from_git(tree)
    for path in tree.paths():
        if path.rpartition("/")[2] == "package.json" and "node_modules/" not in path:
            for field in ("dependencies", "devDependencies", "optionalDependencies"):
                wanted = _json(tree, path).get(field)
                for package, spec in wanted.items() if isinstance(wanted, dict) else ():
                    if isinstance(spec, str) and _GIT_URL.match(spec):
                        yield package
    text = (tree.read_bytes(LOCK, MAX_FILE_BYTES) or b"").decode(errors="replace")
    yield from _GIT_IN_LOCK.findall(text)
