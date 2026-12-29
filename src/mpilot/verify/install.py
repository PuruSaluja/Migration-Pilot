"""Installing the repository's packages (SPEC §9.3): fetch with the network, install without.

*Fetch*: only the package manager runs, in a container that has a clean copy of the manifests
and the lockfile instead of the workspace, and reaches only the package registry. It fills the
package cache and writes the lockfile. *Install*: the repository's own install command runs in
the work container, which has no network; scripts run there, from what was fetched.

npm (P2-22a). `--ignore-scripts` alone does not keep npm from running other people's code
(checked with npm 10.8 and 10.9, which the images have): the `prepare` scripts of git
dependencies, of workspace packages and (`install-links`) of local folders run anyway, and
`git=` in the repository's `.npmrc` names a program to run. So npm starts through `_GUARD`, in
which starting any program but `/bin/true` fails; npm loads no code of the repository or of a
package itself. The options keep an ordinary repository from running into that: `/bin/true`
stands in for the shell, and the copy's `.npmrc` keeps only `_NPMRC_KEYS`. (npm 10.8 does not
use that shell for a local folder it packs, so with `install-links` one that has a `prepare`
script is refused.)

The work container reads the package cache but cannot write to it. npm writes to the cache's
index before it reads it, and takes a failure for "not cached", so the install gets a copy of
the index (`_OFFLINE`); the contents, which are large, stay where they are.

The other package managers still install with the network open (P2-22b to P2-22d).
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
from collections.abc import Iterator, Mapping
from typing import Any, Final

from mpilot.core.types import NetworkMode
from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.base import ExecResult, Sandbox, Workspace
from mpilot.verify.sandbox_io import STAGE_TIMEOUT_S, UnreadableError, put, sh

NPM_HOSTS: Final = frozenset({"registry.npmjs.org", "registry.yarnpkg.com"})
#: npm uses the first one there is.
_NPM_LOCKS: Final = ("npm-shrinkwrap.json", "package-lock.json")
_NPM_MANIFESTS: Final = frozenset({"package.json", *_NPM_LOCKS})
_ARCHIVES: Final = (".tgz", ".tar.gz", ".tar")
_MAX_FILE_BYTES: Final = 100 * 1024 * 1024
#: Runs npm with every way to start a program closed, before npm loads any of its modules.
_GUARD: Final = """
const programs = require('node:child_process');
const spawn = programs.spawn;
const refuse = (cmd) => {
  throw new Error(`[mpilot] nothing runs while the network is open: ${cmd}`);
};
for (const name of ['exec', 'execFile', 'execFileSync', 'execSync', 'fork', 'spawnSync']) {
  programs[name] = refuse;
}
programs.spawn = (cmd, args, options) =>
  cmd === '/bin/true' && !options?.shell ? spawn(cmd, [], options) : refuse(cmd);
require('node:module').syncBuiltinESMExports();
const npm = '/usr/local/lib/node_modules/npm/bin/npm-cli.js';
process.argv.splice(1, 0, npm);
require(npm);
"""
_NPM: Final = ("/usr/local/bin/node", "-e", _GUARD, "--")
_NPM_FLAGS: Final = (
    "--ignore-scripts",
    "--script-shell=/bin/true",
    "--git=/bin/false",
    "--no-audit",
    "--no-fund",
    "--no-update-notifier",
)
#: What the repository's `.npmrc` may say about the fetch: which packages, from where.
_SWITCHES: Final = frozenset(
    {
        *("legacy-peer-deps", "strict-peer-deps", "force", "optional", "production", "dev"),
        *("engine-strict", "prefer-dedupe", "legacy-bundling", "global-style", "workspaces"),
        *("package-lock", "shrinkwrap", "install-links"),
    }
)
_VALUES: Final = frozenset(
    {
        *("registry", "replace-registry-host", "omit", "include", "only", "also", "tag"),
        *("before", "lockfile-version", "install-strategy", "os", "cpu", "libc"),
    }
)
_NPMRC_KEYS: Final = _SWITCHES | _VALUES
#: The same on the command line of an `install_cmd` the owner set, and what makes no difference.
_COMMAND_SWITCHES: Final = _SWITCHES | {
    *("audit", "fund", "progress", "prefer-offline", "silent", "save", "ignore-scripts"),
}
_COMMAND_VALUES: Final = _VALUES | {"loglevel"}
#: `--name=value`, or a switch; a value after a space would be taken for a package's name.
_COMMAND_OPTION = re.compile(r"--(?:([a-z-]+)=[\w.,:/-]+|(?:no-)?([a-z-]+))")
_SCOPED_REGISTRY = re.compile(r"@[\w.~-]+:registry")
_OFFLINE: Final = (
    "export npm_config_offline=true npm_config_audit=false npm_config_fund=false "
    "npm_config_update_notifier=false; "
    'mpilot_from="$npm_config_cache/_cacache"; '
    'if [ -d "$mpilot_from/index-v5" ]; then '
    "{ mpilot_npm=$(mktemp -d) && trap 'rm -rf \"$mpilot_npm\"' EXIT && "
    'mkdir "$mpilot_npm/_cacache" && '
    'cp -R "$mpilot_from/index-v5" "$mpilot_npm/_cacache/" && '
    'ln -s "$mpilot_from/content-v2" "$mpilot_npm/_cacache/" && '
    'export npm_config_cache="$mpilot_npm"; } || '
    '{ echo "[mpilot] the index of the package cache could not be copied" >&2; exit 1; }; fi; '
)
#: `git+ssh://...`, `github:user/repo`, `user/repo`: npm would clone these.
_GIT_SPEC = re.compile(r"git[+:@]|(?:github|gitlab|bitbucket|gist):|\w[\w.-]*/[\w.-]+(?:#.*)?$")
_DEPENDENCIES: Final = ("dependencies", "devDependencies", "optionalDependencies")


async def install(
    sb: Sandbox,
    ws: Workspace,
    detection: EnvDetection,
    tree: TreeReader,
    *,
    update_lock: bool = False,
) -> ExecResult:
    """Install what the manifests in `tree` ask for. `tree` is a commit of the mirror with the
    same manifests as the workspace.

    `update_lock`: after a bump, when the lockfile no longer fits the manifests; the new one is
    put into the workspace. So is the first one of a repository that has none. A failing
    result is the fetch's or the install's; what mpilot adds to it is marked `[mpilot]`."""
    cmd = detection.install_unfrozen_cmd.value if update_lock else detection.profile.install_cmd
    if detection.profile.package_manager != "npm":
        return await sh(sb, cmd, network=NetworkMode.REGISTRY)
    asked = _npm_command(cmd)
    locked = not tree.paths().isdisjoint(_NPM_LOCKS)
    verb, options = asked or ("ci" if locked else "install", [])
    if update_lock:
        verb = "install"
    got = await sb.fetch(
        [*_NPM, verb, *options, *_NPM_FLAGS],
        files=await asyncio.to_thread(_npm_files, tree),
        hosts=NPM_HOSTS,
        take=() if verb == "ci" else _NPM_LOCKS,
        timeout_s=STAGE_TIMEOUT_S,
    )
    unusual = [] if asked else [f"install_cmd is not a plain npm install: fetched for `npm {verb}`"]
    if got.result.exit_code != 0:
        why = await asyncio.to_thread(_why_not_fetched, tree, got.denied)
        return _with_notes(got.result, why + unusual)
    try:
        for name, data in got.files.items():
            await put(sb, ws, name, data)
    except UnreadableError as exc:
        failed = got.result.model_copy(update={"exit_code": 1})
        return _with_notes(failed, [f"the new lockfile cannot be written: {exc}"])
    result = await sh(sb, _OFFLINE + cmd)
    result = result.model_copy(update={"duration_s": got.result.duration_s + result.duration_s})
    return result if result.exit_code == 0 else _with_notes(result, unusual)


def _npm_command(cmd: str) -> tuple[str, list[str]] | None:
    """`npm ci --legacy-peer-deps` as ("ci", ["--legacy-peer-deps"]), or None for a command
    that does something else or more (`cd web && npm ci`, `npm run setup`)."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    options = [word for word in words[1:] if word.startswith("-")]
    verbs = [word for word in words[1:] if not word.startswith("-")]
    if words[:1] != ["npm"] or verbs not in (["ci"], ["install"], ["i"]):
        return None
    for option in options:
        match = _COMMAND_OPTION.fullmatch(option)
        if match is None:
            return None
        with_value, switch = match.groups()
        if with_value not in _COMMAND_VALUES and (with_value or switch) not in _COMMAND_SWITCHES:
            return None
    return ("ci" if verbs == ["ci"] else "install"), options


def _with_notes(result: ExecResult, notes: list[str]) -> ExecResult:
    text = "".join(f"\n[mpilot] {note}" for note in notes)
    return result.model_copy(update={"stderr_tail": result.stderr_tail + text})


def _npm_files(tree: TreeReader) -> dict[str, FileBlob]:
    """The clean copy: manifests, lockfile, packed packages (`file:x.tgz`) and `.npmrc`."""
    files = {}
    for path in tree.paths():
        name = path.rpartition("/")[2]
        if name in _NPM_MANIFESTS or name.lower().endswith(_ARCHIVES):
            data = tree.read_bytes(path, _MAX_FILE_BYTES)
            if data is not None:
                files[path] = FileBlob(mode="100644", data=data)
    if settings := _clean_npmrc(tree.read_text(".npmrc") or ""):
        files[".npmrc"] = FileBlob(mode="100644", data=settings)
    return files


def _clean_npmrc(text: str) -> bytes:
    kept = []
    for line in text.splitlines():
        key, equals, value = (part.strip() for part in line.partition("="))
        known = key.removesuffix("[]") in _NPMRC_KEYS or _SCOPED_REGISTRY.fullmatch(key)
        if known and "${" not in value:
            kept.append(f"{key}{equals}{value}\n")
    return "".join(kept).encode()


def _why_not_fetched(tree: TreeReader, denied: tuple[str, ...]) -> list[str]:
    notes = []
    from_git = sorted(set(_git_dependencies(tree)))
    if from_git:
        notes.append(
            "packages that come straight from a git repository cannot be installed yet: "
            + ", ".join(from_git[:10])
        )
    if denied:
        notes.append(f"only the package registry can be reached; refused: {', '.join(denied[:10])}")
    return notes


def _git_dependencies(tree: TreeReader) -> Iterator[str]:
    for path in tree.paths():
        name = path.rpartition("/")[2]
        if name == "package.json" and "node_modules/" not in path:
            manifest = _json(tree, path)
            for field in _DEPENDENCIES:
                for package, spec in _table(manifest, field).items():
                    if isinstance(spec, str) and _GIT_SPEC.match(spec):
                        yield package
        elif path in _NPM_LOCKS:
            for where, entry in _table(_json(tree, path), "packages").items():
                resolved = entry.get("resolved") if isinstance(entry, dict) else None
                if isinstance(resolved, str) and resolved.startswith("git"):
                    yield where.rpartition("node_modules/")[2]


def _json(tree: TreeReader, path: str) -> Mapping[str, Any]:
    try:
        value = json.loads(tree.read_bytes(path, _MAX_FILE_BYTES) or b"")
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _table(value: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    found = value.get(key)
    return found if isinstance(found, dict) else {}
