"""The fetch of npm, pnpm and yarn classic (SPEC §9.3), checked with the versions the images
have: npm 10.8 and 10.9, pnpm 10.34, yarn 1.22.

"Ignore scripts" alone does not keep them from running other people's code:
- npm runs the `prepare` scripts of git dependencies, of workspace packages and
  (`install-links`) of local folders anyway, and `git=` in `.npmrc` names a program to run;
- pnpm loads the repository's `.pnpmfile.cjs` and that of every plugin (`configDependencies`);
- yarn hands over to the program `.yarnrc` names as `yarn-path`.

So each starts through `_GUARD`, in which no other program starts (but `/bin/true`) and no file
from outside the image is loaded. The options, and settings files that keep only what says
which packages to get and from where, keep an ordinary repository from running into it.
The guard does not reach into worker threads. pnpm starts one, which runs its own
`dist/worker.js` and loads nothing else; look at that again when the images get a new pnpm.
(npm 10.8 does not use our script shell for a local folder it packs, so with `install-links`
one that has a `prepare` script is refused.)

The work container reads the package cache but cannot write to it. What each manager needs to
install from it, without a network (`before`):
- npm writes to the cache's index before it reads it, and takes a failure for "not cached": it
  gets a copy of the index. The contents, which are large, stay where they are;
- pnpm downloads plugins again even when it has them: the fetch leaves them unpacked, in a folder
  of the cache named after the versions and hashes asked for, because runs share the cache;
- yarn copies local folders into its cache: it gets a folder of links to the cached packages.
  It is gone after the install, so Plug'n'Play, which runs packages from the cache, is refused.

Yarn berry is the repository's own copy of yarn (`yarnPath`): see `fetch_yarn.py`.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shlex
from collections.abc import Iterator, Mapping, Set
from functools import partial
from typing import Any, Final, NamedTuple

from mpilot.core.yaml_text import UnusableYamlError, read_yaml
from mpilot.detect.env import EnvDetection
from mpilot.models.artifacts import FileBlob
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.cache import CACHE_ENV, CACHE_MOUNT
from mpilot.verify.fetch import MAX_FILE_BYTES, FetchPlan, copy_files, is_archive

NPM_HOSTS: Final = frozenset({"registry.npmjs.org", "registry.yarnpkg.com"})

#: Runs before the package manager loads any of its modules. A program that may not start looks
#: like one that is not installed: pnpm looks for `ps` when it fails, and tries for ever if that
#: throws.
_GUARD: Final = """
const programs = require('node:child_process');
const Module = require('node:module');
const spawn = programs.spawn;
const refuse = (what) => {
  throw new Error(`[mpilot] nothing runs while the network is open: ${what}`);
};
for (const name of ['exec', 'execFile', 'execFileSync', 'execSync', 'fork', 'spawnSync']) {
  programs[name] = refuse;
}
programs.spawn = (cmd, args, options) => {
  if (cmd === '/bin/true' && !options?.shell) return spawn(cmd, [], options);
  const name = String(cmd).replace(/\\W+/g, '_');
  return spawn(`/nothing-runs-while-the-network-is-open/${name}`, [], {stdio: options?.stdio});
};
Module.syncBuiltinESMExports();
const load = Module._load;
Module._load = (request, parent, isMain) => {
  const path = Module._resolveFilename(request, parent, isMain);
  if (Module.isBuiltin(path) || /^[/](usr|opt)[/]/.test(path)) return load(request, parent, isMain);
  return refuse(path);
};
process.env.YARN_IGNORE_PATH = '1';
"""
_START: Final = "require(process.argv[1]);\n"
#: pnpm may set the exit code and then wait for nothing. (Yarn 4 sets one when it starts.)
_END: Final = "setInterval(() => process.exitCode && process.exit(), 5000).unref();\n"
_PLUGINS: Final = f"{CACHE_MOUNT}/pnpm-config"
_PLUGINS_KEY: Final = "@PLUGINS@"  # in `_KEEP_PLUGINS`, for `_pnpm` to fill in
#: Another run may have kept, or be reading, the same ones: what is there is never changed.
_KEEP_PLUGINS: Final = f"""
process.on('exit', (code) => {{
  const fs = require('node:fs');
  const from = 'node_modules/.pnpm-config';
  const to = '{_PLUGINS}/{_PLUGINS_KEY}';
  if (code || !fs.existsSync(from) || fs.existsSync(to)) return;
  fs.mkdirSync('{_PLUGINS}', {{recursive: true}});
  const made = fs.mkdtempSync('{_PLUGINS}/new-');
  try {{
    fs.cpSync(from, made, {{recursive: true}});
    fs.renameSync(made, to);
  }} catch (error) {{
    fs.rmSync(made, {{recursive: true, force: true}});
    if (!fs.existsSync(to)) throw error;
  }}
}});
"""
_NODE: Final = ("/usr/local/bin/node", "-e")
_NPM: Final = (
    *_NODE,
    _GUARD + _END + _START,
    "--",
    "/usr/local/lib/node_modules/npm/bin/npm-cli.js",
)
_PNPM: Final = (
    *(*_NODE, _GUARD + _END + _KEEP_PLUGINS + _START, "--"),
    "/usr/local/lib/node_modules/pnpm/bin/pnpm.cjs",
)
_YARN: Final = (*_NODE, _GUARD + _END + _START, "--", "/opt/yarn-v1.22.22/bin/yarn.js")

_NPM_FLAGS: Final = (
    "--ignore-scripts",
    "--script-shell=/bin/true",
    "--git=/bin/false",
    "--no-audit",
    "--no-fund",
    "--no-update-notifier",
)
_PNPM_FLAGS: Final = ("--ignore-scripts", "--ignore-pnpmfile")
_YARN_FLAGS: Final = ("--ignore-scripts", "--non-interactive")

#: npm uses the first one there is.
_NPM_LOCKS: Final = ("npm-shrinkwrap.json", "package-lock.json")
_PNPM_LOCK: Final = "pnpm-lock.yaml"
_YARN_LOCK: Final = "yarn.lock"
_WORKSPACE: Final = "pnpm-workspace.yaml"


class _Settings(NamedTuple):
    """Settings by name: those that are on or off, and those that take a value."""

    switches: Set[str]
    values: Set[str]


#: What the repository's settings may say about the fetch: which packages, from where.
_NPMRC: Final = _Settings(
    frozenset(
        {
            *("legacy-peer-deps", "strict-peer-deps", "force", "optional", "production", "dev"),
            *("engine-strict", "prefer-dedupe", "legacy-bundling", "global-style", "workspaces"),
            *("package-lock", "shrinkwrap", "install-links"),
        }
    ),
    frozenset(
        {
            *("registry", "replace-registry-host", "omit", "include", "only", "also", "tag"),
            *("before", "lockfile-version", "install-strategy", "os", "cpu", "libc"),
        }
    ),
)
#: In `.npmrc` as here, in `pnpm-workspace.yaml` in camel case.
_PNPMRC: Final = _Settings(
    frozenset(
        {
            *(
                "auto-install-peers",
                "strict-peer-dependencies",
                "resolve-peers-from-workspace-root",
            ),
            *("dedupe-peer-dependents", "dedupe-direct-deps", "dedupe-injected-deps", "hoist"),
            *("dedupe-peers", "shamefully-hoist", "hoist-workspace-packages", "lockfile"),
            *("prefer-workspace-packages", "inject-workspace-packages", "optional", "production"),
            *("shared-workspace-lockfile", "exclude-links-from-lockfile", "engine-strict", "dev"),
            *("lockfile-include-tarball-url", "ignore-compatibility-db", "block-exotic-subdeps"),
            *("allow-unused-patches", "allow-non-applied-patches", "ignore-patch-failures"),
            *("minimum-release-age-loose", "disallow-workspace-cycles", "save-workspace-protocol"),
            *("package-manager-strict", "package-manager-strict-version"),
        }
    ),
    frozenset(
        {
            *("registry", "tag", "resolution-mode", "link-workspace-packages", "node-linker"),
            *("hoist-pattern", "public-hoist-pattern", "peers-suffix-max-length"),
            *("registry-supports-time-field", "minimum-release-age", "minimum-release-age-exclude"),
            *("trust-policy", "trust-policy-exclude", "node-version", "pnpmfile-checksum"),
        }
    ),
)
#: What only `pnpm-workspace.yaml` can say.
_PNPM_TABLES: Final = frozenset(
    {
        *("packages", "catalog", "catalogs", "overrides", "packageExtensions"),
        *("patchedDependencies", "peerDependencyRules", "allowedDeprecatedVersions"),
        *("supportedArchitectures", "ignoredOptionalDependencies", "onlyBuiltDependencies"),
        *("ignoredBuiltDependencies", "neverBuiltDependencies", "allowBuilds"),
        *("configDependencies", "catalogMode", "cleanupUnusedCatalogs"),
    }
)
_YARNRC: Final = _Settings(
    frozenset(
        {
            *("ignore-engines", "ignore-optional", "ignore-platform", "production", "flat"),
            *("workspaces-experimental", "pure-lockfile"),
        }
    ),
    frozenset({"registry", "yarn-offline-mirror", "network-timeout", "network-concurrency"}),
)

#: The same on the command line of an `install_cmd` the owner set, and what makes no difference.
_NPM_OPTIONS: Final = _Settings(
    _NPMRC.switches
    | {"audit", "fund", "progress", "prefer-offline", "silent", "save", "ignore-scripts"},
    _NPMRC.values | {"loglevel"},
)
_PNPM_OPTIONS: Final = _Settings(
    _PNPMRC.switches
    | {*("frozen-lockfile", "prefer-frozen-lockfile", "prod", "prefer-offline", "silent")}
    | {*("ignore-scripts", "recursive", "force", "color")},
    _PNPMRC.values | {"reporter", "loglevel"},
)
_YARN_OPTIONS: Final = _Settings(
    _YARNRC.switches
    | {*("frozen-lockfile", "prod", "non-interactive", "progress", "silent", "ignore-scripts")}
    | {*("prefer-offline", "check-files", "force", "verbose")},
    _YARNRC.values,
)
_OPTION: Final = re.compile(r"--([a-z-]+)(?:=(\w[\w.,:/-]*))?")
_SCOPED_REGISTRY: Final = re.compile(r"@[\w.~-]+:registry")

_COPY_FAILED: Final = (
    '{ echo "[mpilot] the package cache could not be prepared for the install" >&2; exit 1; }; '
)
_BEFORE_NPM: Final = (
    "export npm_config_offline=true npm_config_audit=false npm_config_fund=false "
    "npm_config_update_notifier=false; "
    'mpilot_from="$npm_config_cache/_cacache"; '
    'if [ -d "$mpilot_from/index-v5" ]; then '
    "{ mpilot_npm=$(mktemp -d) && trap 'rm -rf \"$mpilot_npm\"' EXIT && "
    'mkdir "$mpilot_npm/_cacache" && '
    'cp -R "$mpilot_from/index-v5" "$mpilot_npm/_cacache/" && '
    'ln -s "$mpilot_from/content-v2" "$mpilot_npm/_cacache/" && '
    f'export npm_config_cache="$mpilot_npm"; }} || {_COPY_FAILED}fi; '
)
_BEFORE_PNPM: Final = "export npm_config_offline=true npm_config_update_notifier=false; "
_BEFORE_PNPM_PLUGINS: Final = (
    "{ mkdir -p node_modules && rm -rf node_modules/.pnpm-config && "
    f"cp -R {_PLUGINS}/{_PLUGINS_KEY} node_modules/.pnpm-config; }} || {_COPY_FAILED}"
)
_YARN_CACHE: Final = f"{CACHE_ENV['YARN_CACHE_FOLDER']}/v6"
_BEFORE_YARN: Final = (
    "{ mpilot_yarn=$(mktemp -d) && trap 'mpilot_code=$?; "
    'if grep -qsF "$mpilot_yarn" .pnp.js; then '
    'echo "[mpilot] yarn with .pnp.js instead of node_modules is not supported yet" >&2; '
    'mpilot_code=1; fi; rm -rf "$mpilot_yarn"; exit "$mpilot_code"'
    "' EXIT && "
    'mkdir "$mpilot_yarn/v6" && '
    f"if [ -d {_YARN_CACHE} ]; then find {_YARN_CACHE} -mindepth 1 -maxdepth 1 "
    '-exec ln -s -t "$mpilot_yarn/v6" {} +; fi && '
    f'export YARN_CACHE_FOLDER="$mpilot_yarn"; }} || {_COPY_FAILED}'
)

#: `git+ssh://...`, `github:user/repo`, `user/repo`: these come from a git repository.
_GIT_SPEC: Final = re.compile(
    r"git[+:@]|(?:github|gitlab|bitbucket|gist):|\w[\w.-]*/[\w.-]+(?:#.*)?$"
)
_GIT_HOSTS: Final = (
    r"git[+:@]|https://(?:codeload\.github\.com|github\.com|gitlab\.com|bitbucket\.org)/"
)
_GIT_IN_PNPM_LOCK: Final = re.compile(rf"^ +'?(@?[^@'\s]+)@(?:{_GIT_HOSTS})", re.MULTILINE)
_GIT_IN_YARN_LOCK: Final = re.compile(
    rf'^"?(@?[^@"\s]+)@[^\n]*:\n(?: [^\n]*\n)*? +resolved "(?:{_GIT_HOSTS})', re.MULTILINE
)
_DEPENDENCIES: Final = ("dependencies", "devDependencies", "optionalDependencies")


def plan_node_fetch(
    detection: EnvDetection, tree: TreeReader, cmd: str, update_lock: bool
) -> FetchPlan | None:
    """The fetch for the install command `cmd`; None for another package manager."""
    manager = detection.profile.package_manager
    if manager == "npm":
        return _npm(tree, cmd, update_lock)
    if manager == "pnpm":
        return _pnpm(tree, cmd, update_lock)
    if manager == "yarn" and detection.node and detection.node.yarn_flavor == "classic":
        return _yarn(tree, cmd, update_lock)
    return None


def _npm(tree: TreeReader, cmd: str, update_lock: bool) -> FetchPlan:
    asked = _read_command(
        cmd, "npm", {"ci": "ci", "install": "install", "i": "install"}, _NPM_OPTIONS
    )
    locked = not tree.paths().isdisjoint(_NPM_LOCKS)
    verb, options = asked or ("ci" if locked else "install", [])
    if update_lock:
        verb = "install"
    names = {"package.json", *_NPM_LOCKS}
    files = copy_files(tree, lambda path, name: name in names or is_archive(name))
    _add(files, ".npmrc", _clean_npmrc(tree.read_text(".npmrc") or "", _NPMRC))
    return FetchPlan(
        argv=(*_NPM, verb, *options, *_NPM_FLAGS),
        files=files,
        hosts=NPM_HOSTS,
        take=() if verb == "ci" else _NPM_LOCKS,
        before=_BEFORE_NPM,
        from_git=partial(_from_git, tree),
        notes=() if asked else (_not_plain("npm", verb),),
    )


def _pnpm(tree: TreeReader, cmd: str, update_lock: bool) -> FetchPlan:
    asked = _read_command(cmd, "pnpm", {"install": "install", "i": "install"}, _PNPM_OPTIONS)
    options = asked[1] if asked else []
    frozen = _PNPM_LOCK in tree.paths() and not update_lock
    if frozen and "--no-frozen-lockfile" not in options:
        verb = "fetch"  # what the lockfile names, whatever the manifests say
        options = [o for o in options if o in ("--prod", "--production", "--dev")]
    else:
        verb = "install"
        frozen = False
        options = [o for o in options if "frozen-lockfile" not in o]
        options += ["--no-frozen-lockfile", "--config.enable-modules-dir=false"]
    settings = _pnpm_workspace(tree)
    plugins = _table(
        settings if "configDependencies" in settings else _in_manifest(tree), "configDependencies"
    )
    key = hashlib.sha256(json.dumps(plugins).encode()).hexdigest()
    keep = _KEEP_PLUGINS.replace(_PLUGINS_KEY, key) if plugins else ""
    patches = _patches(tree, settings)
    names = {"package.json", "package.json5", "package.yaml", _PNPM_LOCK}
    files = copy_files(
        tree, lambda path, name: name in names or path in patches or is_archive(name)
    )
    npmrc = _Settings(_NPMRC.switches | _PNPMRC.switches, _NPMRC.values | _PNPMRC.values)
    _add(files, ".npmrc", _clean_npmrc(tree.read_text(".npmrc") or "", npmrc))
    if settings:  # JSON is YAML
        _add(files, _WORKSPACE, json.dumps(settings).encode())
    return FetchPlan(
        argv=(*(a.replace(_KEEP_PLUGINS, keep) for a in _PNPM), verb, *options, *_PNPM_FLAGS),
        files=files,
        hosts=NPM_HOSTS,
        take=() if frozen else (_PNPM_LOCK,),
        before=_BEFORE_PNPM + (_BEFORE_PNPM_PLUGINS.replace(_PLUGINS_KEY, key) if plugins else ""),
        from_git=partial(_from_git, tree),
        notes=() if asked else (_not_plain("pnpm", verb),),
    )


def _yarn(tree: TreeReader, cmd: str, update_lock: bool) -> FetchPlan:
    asked = _read_command(cmd, "yarn", {"install": "install", "": "install"}, _YARN_OPTIONS)
    frozen = ["--frozen-lockfile"] if _YARN_LOCK in tree.paths() else []
    options = asked[1] if asked else frozen
    if update_lock:
        options = [o for o in options if o not in ("--frozen-lockfile", "--pure-lockfile")]
    names = {"package.json", _YARN_LOCK}
    files = copy_files(tree, lambda path, name: name in names or is_archive(name))
    _add(files, ".npmrc", _clean_npmrc(tree.read_text(".npmrc") or "", _NPMRC))
    _add(files, ".yarnrc", _clean_yarnrc(tree.read_text(".yarnrc") or ""))
    return FetchPlan(
        argv=(*_YARN, "install", *options, *_YARN_FLAGS),
        files=files,
        hosts=NPM_HOSTS,
        take=() if "--frozen-lockfile" in options else (_YARN_LOCK,),
        before=_BEFORE_YARN,
        from_git=partial(_from_git, tree),
        notes=() if asked else (_not_plain("yarn", " ".join(["install", *options])),),
    )


def _not_plain(manager: str, verb: str) -> str:
    return f"install_cmd is not a plain {manager} install: fetched for `{manager} {verb}`"


def _add(files: dict[str, FileBlob], name: str, data: bytes) -> None:
    if data:
        files[name] = FileBlob(mode="100644", data=data)


# --- the install command -------------------------------------------------------------------------


def _read_command(
    cmd: str, program: str, verbs: Mapping[str, str], known: _Settings
) -> tuple[str, list[str]] | None:
    """`npm ci --omit dev` as ("ci", ["--omit=dev"]), or None for a command that does
    something else or more (`cd web && npm ci`, `npm run setup`), or has an unknown option."""
    try:
        words = shlex.split(cmd)
    except ValueError:
        return None
    if words[:1] != [program]:
        return None
    given: list[str] = []
    options = []
    rest = iter(words[1:])
    for word in rest:
        if not word.startswith("-"):
            given.append(word)
            continue
        if word[2:] in known.values:
            word = f"{word}={next(rest, '')}"
        match = _OPTION.fullmatch(word)
        if match is None:
            return None
        name, value = match.groups()
        is_switch = {name, name.removeprefix("no-")} & known.switches
        if not is_switch and not (value and name in known.values):
            return None
        options.append(word)
    verb = verbs.get(" ".join(given))
    return None if verb is None else (verb, options)


# --- settings ------------------------------------------------------------------------------------


def _clean_npmrc(text: str, known: _Settings) -> bytes:
    kept = []
    for line in text.splitlines():
        key, equals, value = (part.strip() for part in line.partition("="))
        name = key.removesuffix("[]")
        wanted = name in known.switches | known.values or _SCOPED_REGISTRY.fullmatch(key)
        if wanted and "${" not in value:
            kept.append(f"{key}{equals}{value}\n")
    return "".join(kept).encode()


_YARNRC_LINE: Final = re.compile(r'("?)([@\w:.~-]+)\1:?[ \t]+("[^"\\]*"|[\w.:/@-]+)[ \t]*')
_YARNRC_OPTION: Final = re.compile(r"--(?:install\.)?(?:no-)?([a-z-]+)")


def _clean_yarnrc(text: str) -> bytes:
    kept = []
    for line in text.splitlines():
        match = _YARNRC_LINE.fullmatch(line)
        if match is None:
            continue
        _, key, value = match.groups()
        option = _YARNRC_OPTION.fullmatch(key)
        if option is not None:
            wanted = option[1] in _YARNRC.switches
        else:
            wanted = key in _YARNRC.switches | _YARNRC.values or bool(
                _SCOPED_REGISTRY.fullmatch(key)
            )
        if key == "yarn-offline-mirror":  # yarn writes there: no other folder than the copy's
            folder = value.strip('"')
            wanted = not folder.startswith("/") and ".." not in folder.split("/")
        if wanted:
            kept.append(f'"{key}" {value}\n')
    return "".join(kept).encode()


def _camel(name: str) -> str:
    return re.sub(r"-([a-z])", lambda match: match[1].upper(), name)


_WORKSPACE_KEYS: Final = _PNPM_TABLES | {_camel(n) for n in _PNPMRC.switches | _PNPMRC.values}


def _pnpm_workspace(tree: TreeReader) -> dict[str, Any]:
    """The settings of `pnpm-workspace.yaml` the fetch needs; none if the file is unusable."""
    try:
        value = read_yaml(tree.read_text(_WORKSPACE) or "")
    except UnusableYamlError:
        return {}  # pnpm says what is wrong with it, in the install
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in value if key in _WORKSPACE_KEYS}


def _in_manifest(tree: TreeReader) -> Mapping[str, Any]:
    """The settings in the root `package.json`; the same one in the workspace file wins."""
    return _table(_json(tree, "package.json"), "pnpm")


def _patches(tree: TreeReader, settings: Mapping[str, Any]) -> set[str]:
    """The patch files pnpm reads: their hashes are in the lockfile. Other names are not taken: a
    "patch" called `.npmrc` would be a settings file nobody has cleaned."""
    in_manifest = _table(_in_manifest(tree), "patchedDependencies")
    named = [*in_manifest.values(), *_table(settings, "patchedDependencies").values()]
    paths = {posixpath.normpath(path) for path in named if isinstance(path, str)}
    return {path for path in paths if path.endswith((".patch", ".diff"))}


# --- packages from git ---------------------------------------------------------------------------


def _from_git(tree: TreeReader) -> Iterator[str]:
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
        elif path in (_PNPM_LOCK, _YARN_LOCK):
            pattern = _GIT_IN_PNPM_LOCK if path == _PNPM_LOCK else _GIT_IN_YARN_LOCK
            text = (tree.read_bytes(path, MAX_FILE_BYTES) or b"").decode(errors="replace")
            yield from pattern.findall(text)


def _json(tree: TreeReader, path: str) -> Mapping[str, Any]:
    try:
        value = json.loads(tree.read_bytes(path, MAX_FILE_BYTES) or b"")
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _table(value: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    found = value.get(key)
    return found if isinstance(found, dict) else {}
