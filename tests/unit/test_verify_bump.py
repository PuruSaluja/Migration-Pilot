"""P3-07, P3-08 (FR-8): what the bump changes in the manifests and how it judges the result. The
install and the listing of what it gave are stand-ins here; `test_bump_docker.py` and
`test_bump_pnpm_yarn_docker.py` run the real ones."""

from __future__ import annotations

import asyncio
import json
import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from mpilot.core.errors import InputError
from mpilot.core.types import FailureCategory
from mpilot.detect.env import detect_env
from mpilot.models.artifacts import FileBlob
from mpilot.models.domain import Ecosystem, MigrationKind, MigrationSpec, PackageChange
from mpilot.sandbox.base import ExecResult
from mpilot.testing.infra_doubles import BlobTree, FakeSandbox, MemoryWorkspace
from mpilot.verify import bump as bump_module
from mpilot.verify import catalogs
from mpilot.verify.bump import BumpError, BumpResult, bump, meets, set_ranges
from mpilot.verify.install import InstallResult

DIGEST = "mpilot/node@sha256:" + "a" * 64


def manifest(**sections: Any) -> dict[str, Any]:
    return {"name": "repo", "scripts": {"test": "jest"}, **sections}


def listed(**versions: str) -> dict[str, Any]:
    """What `npm ls` answers; `_` stands for `-`, `at_types_` for `@types/`."""
    return {"dependencies": {_name(k): {"version": v} for k, v in versions.items()}}


def _name(key: str) -> str:
    return key.replace("at_types_", "@types/").replace("_", "-")


def spec(to: str, *names: str, kind: MigrationKind = MigrationKind.BUMP) -> MigrationSpec:
    return MigrationSpec(
        kind=kind,
        ecosystem=Ecosystem.NODE,
        packages=[PackageChange(name=n, to_version=to) for n in names or ("react",)],
        goal_text="upgrade",
        assumptions=[],
    )


class Npm(FakeSandbox):
    """`npm ls`, or our script, writes the next of `answers` where the command says."""

    def __init__(self, ws: MemoryWorkspace, answers: Sequence[object]) -> None:
        super().__init__()
        self.ws = ws
        self.answers = list(answers)
        self.orders: list[dict[str, Any]] = []

    async def exec(self, argv: Sequence[str], **kw: Any) -> ExecResult:
        result = await super().exec(argv, **kw)
        command = argv[-1]
        if command.startswith(("npm ls", "node -e", "yarn node -e")):
            out = command.rsplit("> ", 1)[-1]
            if not command.startswith("npm"):
                self.orders.append(json.loads(shlex.split(command)[-1]))
                out = self.orders[-1]["out"]
            answer = self.answers.pop(0)
            if answer is not None:
                text = answer if isinstance(answer, str) else json.dumps(answer)
                self.ws.files[out] = FileBlob(mode="100644", data=text.encode())
        return result


@dataclass
class World:
    files: Mapping[str, str]
    monkeypatch: pytest.MonkeyPatch
    #: What each `npm ls` answers, one per install.
    answers: Sequence[object] = ()
    exit_code: int = 0
    stderr: str = ""
    stdout: str = ""
    #: The manifests each install got, and the arguments of the last one.
    installs: list[dict[str, str]] = field(default_factory=list)
    asked: dict[str, Any] = field(default_factory=dict)
    ws: MemoryWorkspace = field(init=False)
    sb: Npm = field(init=False)

    def run(self, target: MigrationSpec) -> BumpResult:
        blobs = {p: FileBlob(mode="100644", data=t.encode()) for p, t in self.files.items()}
        tree = BlobTree("0" * 40, blobs)
        self.ws = MemoryWorkspace(files=dict(blobs))
        self.sb = self.ws.sandbox = Npm(self.ws, self.answers)
        self.ws.sandbox = self.sb
        detection = detect_env(tree, image_ref=lambda tag: DIGEST)

        async def install(
            sb: Any, ws: Any, det: Any, committed: BlobTree, **kw: Any
        ) -> InstallResult:
            self.installs.append(
                {
                    p: committed.read_text(p) or ""
                    for p in committed.paths()
                    if p.endswith("package.json")
                }
            )
            self.asked = kw
            return InstallResult(
                exit_code=self.exit_code,
                stdout_tail=self.stdout,
                stderr_tail=self.stderr,
                duration_s=1.0,
                truncated=False,
                notes=("electron wants a download",),
            )

        async def record() -> BlobTree:
            return BlobTree("1" * 40, dict(self.ws.files))

        self.monkeypatch.setattr(bump_module, "install", install)
        return asyncio.run(
            bump(
                self.sb,
                self.ws,
                detection,
                tree,
                target,
                record=record,
                allow_downloads=frozenset({"electron"}),
            )
        )

    def now(self, path: str = "package.json") -> dict[str, Any]:
        data = json.loads(self.ws.files[path].data)
        assert isinstance(data, dict)
        return data


def world(
    monkeypatch: pytest.MonkeyPatch, root: Mapping[str, Any], *answers: object, **files: str
) -> World:
    all_files = {"package.json": json.dumps(root, indent=2) + "\n", **files}
    return World(all_files, monkeypatch, answers)


REACT_17 = manifest(
    dependencies={"react": "^17.0.2", "react-dom": "~17.0.2", "lodash": "^4.17.0"},
    devDependencies={"@types/react": "^17.0.5"},
)
REACT_18 = listed(react="18.3.1", react_dom="18.3.1", at_types_react="18.3.3")


def test_the_family_the_repository_has_moves_with_the_named_package(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, REACT_17, REACT_18)
    done = w.run(spec("18"))
    assert w.now()["dependencies"] == {"react": "^18", "react-dom": "~18", "lodash": "^4.17.0"}
    assert w.now()["devDependencies"] == {"@types/react": "^18"}
    assert done.changes == (
        "react ^17.0.2 -> ^18 (package.json)",
        "react-dom ~17.0.2 -> ~18 (package.json)",
        "@types/react ^17.0.5 -> ^18 (package.json)",
    )
    assert done.warnings == ("electron wants a download",)
    assert len(w.installs) == 1
    assert json.loads(w.installs[0]["package.json"]) == w.now()
    assert w.asked == {"update_lock": True, "allow_downloads": frozenset({"electron"})}
    ls = [argv[-1] for argv in w.sb.execs if argv[-1].startswith("npm ls")]
    assert ls == ["npm ls --json --all -- react react-dom @types/react > .mpilot-ls.json"]


def test_nothing_else_of_a_manifest_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    text = (
        '{"name":"repo",\n\t"scripts": {"test": "jest"},\n'
        '\t"files": ["a",  "b"],\n\t"dependencies": {\n\t\t"react":   "^17.0.0"  }\n}'
    )
    w = World({"package.json": text}, monkeypatch, [listed(react="18.0.0")])
    w.run(spec("18"))
    assert w.ws.files["package.json"].data.decode() == text.replace('"^17.0.0"', '"^18"')


def test_the_later_of_two_keys_is_the_one_that_counts() -> None:
    text = '{"dependencies": {"a": "1", "a": "2"}}'
    changed = set_ranges(text, {("dependencies", "a"): "3"})
    assert changed == '{"dependencies": {"a": "1", "a": "3"}}'


@pytest.mark.parametrize(
    ("old", "to", "new"),
    [
        ("17.0.2", "18", "18"),  # a pin and a partial target: npm reads it as 18.x
        ("=17.0.2", "18.2.0", "18.2.0"),
        ("~17.0.0", "18.2", "~18.2"),
        ("17.x", "18", "^18"),
        (">=16 <18", "18", "^18"),
        ("^16 || ^17", "18", "^18"),
        ("*", "18", "^18"),
        ("latest", "18", "^18"),
    ],
)
def test_the_new_range_keeps_the_style(
    monkeypatch: pytest.MonkeyPatch, old: str, to: str, new: str
) -> None:
    found = "18.2.0"
    w = world(monkeypatch, manifest(dependencies={"react": old}), listed(react=found))
    w.run(spec(to))
    assert w.now()["dependencies"]["react"] == new


@pytest.mark.parametrize("old", ["^18.2.0", "~18.0.0", "18.3.1"])
def test_a_range_that_is_already_there_stays(monkeypatch: pytest.MonkeyPatch, old: str) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": old}), listed(react="18.3.1"))
    done = w.run(spec("18"))
    assert w.now()["dependencies"]["react"] == old
    assert done.changes == ()
    assert len(w.installs) == 1


def test_a_range_that_lets_npm_go_too_far_becomes_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(
        monkeypatch,
        manifest(dependencies={"react": "^17.0.0"}),
        listed(react="18.3.1"),
        listed(react="18.2.0"),
    )
    done = w.run(spec("18.2.0"))
    assert [json.loads(i["package.json"])["dependencies"]["react"] for i in w.installs] == [
        "^18.2.0",
        "18.2.0",
    ]
    assert done.changes == ("react ^17.0.0 -> 18.2.0 (package.json)",)


@pytest.mark.parametrize("found", ["17.0.2", None, "19.0.0-rc.1"])
def test_a_version_that_stays_wrong_escalates(
    monkeypatch: pytest.MonkeyPatch, found: str | None
) -> None:
    answer = listed(react=found) if found else {"dependencies": {}}
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}), answer, answer)
    with pytest.raises(BumpError, match=r"did not take: react in package\.json") as raised:
        w.run(spec("18"))
    assert raised.value.category is FailureCategory.TRANSITIVE_INCOMPAT
    assert len(w.installs) == 2


@pytest.mark.parametrize(
    ("version", "target", "yes"),
    [
        ("18.3.1", "18", True),
        ("18.3.1", "18.3", True),
        ("18.3.1", "18.3.1", True),
        ("18.3.1+build", "18.3.1", True),
        ("18.3.1", "18.2", False),
        ("18.3.1", "18.3.0", False),
        ("181.0.0", "18", False),
        ("18.0.0-rc.1", "18", False),
        ("19.0.0-rc.1", "19.0.0-rc.1", True),
        ("nonsense", "18", False),
    ],
)
def test_meets(version: str, target: str, yes: bool) -> None:
    assert meets(version, target) is yes


def test_a_peer_range_gets_wider_beside_a_range_that_is_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manifest(
        devDependencies={"react": "^17.0.0", "react-dom": "^17.0.0"},
        peerDependencies={"react": "^16.8 || ^17.0.0", "react-dom": ">=16"},
    )
    w = world(monkeypatch, root, listed(react="18.3.1", react_dom="18.3.1"))
    w.run(spec("18"))
    assert w.now()["peerDependencies"] == {
        "react": "^16.8 || ^17.0.0 || ^18",
        "react-dom": ">=16",  # it admits 18 already
    }
    assert w.now()["devDependencies"] == {"react": "^18", "react-dom": "^18"}


def test_a_peer_range_on_its_own_is_replaced_and_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(
        monkeypatch,
        manifest(peerDependencies={"react": "^17.0.0"}),
        listed(react="18.3.1"),
    )
    w.run(spec("18"))
    assert w.now()["peerDependencies"] == {"react": "^18"}


def test_workspaces_are_bumped_and_checked_where_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manifest(workspaces=["packages/*"], dependencies={"react": "^17.0.0"})
    package = json.dumps({"name": "a", "dependencies": {"react": "^17.0.0"}})
    answer = {
        "dependencies": {
            "react": {"version": "18.3.1"},
            "a": {"version": "1.0.0", "dependencies": {"react": {"version": "17.0.2"}}},
        }
    }
    w = world(monkeypatch, root, answer, answer, **{"packages/a/package.json": package})
    with pytest.raises(BumpError, match=r"react in packages/a/package\.json is 17\.0\.2"):
        w.run(spec("18"))
    # only what was wrong was tried again, as the target itself
    assert w.now("packages/a/package.json")["dependencies"]["react"] == "18"
    assert w.now()["dependencies"]["react"] == "^18"
    good = {**answer, "dependencies": {**answer["dependencies"], "a": {"version": "1.0.0"}}}
    w = world(monkeypatch, root, good, **{"packages/a/package.json": package})
    assert len(w.run(spec("18")).changes) == 2  # hoisted: the root's version is the workspace's


def test_a_package_the_repository_does_not_list_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, manifest(dependencies={"lodash": "^4.0.0"}))
    with pytest.raises(InputError, match="not a dependency of this repository: react"):
        w.run(spec("18"))
    assert w.installs == []


def test_an_alias_cannot_be_bumped_and_one_in_the_family_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": "npm:preact@^10"}))
    with pytest.raises(InputError, match="not a version range"):
        w.run(spec("18"))
    root = manifest(dependencies={"react": "^17.0.0", "react-dom": "file:../react-dom"})
    w = world(monkeypatch, root, listed(react="18.3.1"))
    done = w.run(spec("18"))
    assert w.now()["dependencies"]["react-dom"] == "file:../react-dom"
    assert any("react-dom in package.json" in warning for warning in done.warnings)


def test_the_family_is_never_taken_back_to_an_older_major(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manifest(dependencies={"react": "^17.0.0", "react-dom": "^19.0.0"})
    w = world(monkeypatch, root, listed(react="18.3.1"))
    done = w.run(spec("18"))
    assert w.now()["dependencies"]["react-dom"] == "^19.0.0"
    assert any("already past 18" in warning for warning in done.warnings)


@pytest.mark.parametrize(
    ("said", "category"),
    [
        ("npm error code ERESOLVE", FailureCategory.TRANSITIVE_INCOMPAT),
        ("npm error code EOVERRIDE", FailureCategory.TRANSITIVE_INCOMPAT),
        ("npm error code E500", FailureCategory.ENV_INSTALL),
    ],
)
def test_an_install_that_fails_escalates(
    monkeypatch: pytest.MonkeyPatch, said: str, category: FailureCategory
) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}))
    w.exit_code, w.stderr = 1, said
    with pytest.raises(BumpError, match=said) as raised:
        w.run(spec("18"))
    assert raised.value.category is category


@pytest.mark.parametrize("answer", [None, "not json", "[]", "[" * 100_000])
def test_no_answer_from_npm_ls_escalates(monkeypatch: pytest.MonkeyPatch, answer: object) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}), answer)
    with pytest.raises(BumpError, match="npm ls could not say") as raised:
        w.run(spec("18"))
    assert raised.value.category is FailureCategory.ENV_INSTALL


def test_what_npm_ls_has_against_a_bumped_package_is_passed_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    problems = [
        "invalid: react@18.3.1 /workspace/node_modules/react",
        "extraneous: left@1.0.0 /workspace/node_modules/left",
    ]
    answer = {**listed(react="18.3.1"), "problems": problems}
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}), answer)
    done = w.run(spec("18"))
    assert [x for x in done.warnings if x.startswith("npm ls")] == [f"npm ls: {problems[0]}"]


def test_the_list_file_does_not_overwrite_one_of_the_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(
        monkeypatch,
        manifest(dependencies={"react": "^17.0.0"}),
        listed(react="18.3.1"),
        **{".mpilot-ls.json": "theirs"},
    )
    w.run(spec("18"))
    assert w.sb.execs[0][-1].endswith("> .mpilot-ls-1.json")


def test_deprecation_changes_no_version_and_replacement_is_not_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}))
    done = w.run(spec("19.0.0", kind=MigrationKind.DEPRECATION))
    assert done.changes == ()
    assert w.installs == []
    with pytest.raises(InputError, match="not supported yet"):
        w.run(spec("19.0.0", kind=MigrationKind.REPLACE))


# --- pnpm and yarn -------------------------------------------------------------------------------

PNPM = {"pnpm-lock.yaml": "lockfileVersion: '9.0'\n"}
BERRY = {"yarn.lock": "__metadata:\n  version: 8\n"}


def gave(*conflicts: object, **places: Mapping[str, str]) -> dict[str, Any]:
    """What our script answers; `root` stands for the root, `a` for `packages/a`."""
    folders = {"" if k == "root" else f"packages/{k}": {**v} for k, v in places.items()}
    return {"versions": folders, "conflicts": list(conflicts)}


@pytest.mark.parametrize(
    ("files", "program"),
    [
        (PNPM, "node -e "),
        ({"yarn.lock": "# yarn lockfile v1\n"}, "node -e "),
        (BERRY, "yarn node -e "),
    ],
    ids=["pnpm", "classic", "berry"],
)
def test_pnpm_and_yarn_are_asked_place_by_place(
    monkeypatch: pytest.MonkeyPatch, files: dict[str, str], program: str
) -> None:
    root = manifest(workspaces=["packages/*"], dependencies={"react": "^17.0.0"})
    package = json.dumps({"name": "a", "dependencies": {"react": "^17.0.0"}})
    more = {"packages/a/package.json": package, **files}
    if files is PNPM:
        more["pnpm-workspace.yaml"] = "packages: ['packages/*']\n"
    bad = gave(root={"react": "18.3.1"}, a={"react": "17.0.2"})
    w = world(monkeypatch, root, bad, bad, **more)
    with pytest.raises(BumpError, match=r"react in packages/a/package\.json is 17\.0\.2"):
        w.run(spec("18"))
    good = gave("widget wants 17", 5, root={"react": "18.3.1"}, a={"react": "18.0.0"})
    w = world(monkeypatch, root, good, **more)
    done = w.run(spec("18"))
    assert done.warnings == ("electron wants a download", "peer conflict: widget wants 17")
    assert w.sb.orders == [
        {"out": ".mpilot-ls.json", "places": ["", "packages/a"], "names": ["react"]}
    ]
    assert any(argv[-1].startswith(program) for argv in w.sb.execs)


@pytest.mark.parametrize("answer", [None, "no", "[]", {}, {"versions": [], "conflicts": 1}])
def test_an_answer_that_says_nothing_never_passes(
    monkeypatch: pytest.MonkeyPatch, answer: object
) -> None:
    w = world(
        monkeypatch, manifest(dependencies={"react": "^17.0.0"}), answer, answer, None, **PNPM
    )
    with pytest.raises(BumpError, match=r"could not say|not installed"):
        w.run(spec("18"))


def test_a_peer_range_alone_need_not_be_installed_where_it_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manifest(workspaces=["packages/*"], devDependencies={"react": "^17.0.0"})
    package = json.dumps({"name": "a", "peerDependencies": {"react": "^17.0.0"}})
    more = {"packages/a/package.json": package, **BERRY}
    w = world(monkeypatch, root, gave(root={"react": "18.3.1"}), **more)
    assert len(w.run(spec("18")).changes) == 2
    nowhere = gave(root={})
    alone = manifest(peerDependencies={"react": "^17.0.0"})
    w = world(monkeypatch, alone, nowhere, nowhere, **BERRY)
    with pytest.raises(BumpError, match="is not installed"):
        w.run(spec("18"))


@pytest.mark.parametrize(
    ("said", "category"),
    [
        ("ERR_PNPM_PEER_DEP_ISSUES", FailureCategory.TRANSITIVE_INCOMPAT),
        ("ERR_PNPM_FETCH_500", FailureCategory.ENV_INSTALL),
    ],
)
def test_what_pnpm_says_on_stdout_is_read(
    monkeypatch: pytest.MonkeyPatch, said: str, category: FailureCategory
) -> None:
    w = world(monkeypatch, manifest(dependencies={"react": "^17.0.0"}), **PNPM)
    w.exit_code, w.stdout = 1, said
    with pytest.raises(BumpError, match=said) as raised:
        w.run(spec("18"))
    assert raised.value.category is category


@pytest.mark.parametrize(
    ("fields", "named"),
    [
        ({"resolutions": {"**/react": "17.0.2", "@x/react": "1"}}, r"resolutions .* \*\*/react\)"),
        ({"pnpm": {"overrides": {"react@17": "17.0.2"}}}, r"pnpm\.overrides .* react@17\)"),
        ({"resolutions": ["react"], "pnpm": 1}, r"not 18$"),
    ],
)
def test_what_holds_a_version_back_is_named(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], named: str
) -> None:
    old = gave(root={"react": "17.0.2"})
    root = manifest(dependencies={"react": "^17.0.0"}, **fields)
    w = world(monkeypatch, root, old, old, **PNPM)
    with pytest.raises(BumpError, match=named):
        w.run(spec("18"))


# --- catalogs ------------------------------------------------------------------------------------

CATALOGS = """# ours
catalog:
  react: ^17.0.0   # keep
  'react-dom': "17.0.2"
catalogs:
  types: {'@types/react': ~17.0.1}
"""


def test_a_range_in_a_catalog_is_changed_there(monkeypatch: pytest.MonkeyPatch) -> None:
    root = manifest(
        dependencies={"react": "catalog:", "react-dom": "catalog:default"},
        devDependencies={"@types/react": "catalog:types"},
    )
    found = {"react": "18.3.1", "react-dom": "18.3.1", "@types/react": "18.0.1"}
    w = world(monkeypatch, root, gave(root=found), **{**PNPM, "pnpm-workspace.yaml": CATALOGS})
    done = w.run(spec("18"))
    assert w.ws.files["pnpm-workspace.yaml"].data.decode() == (
        CATALOGS.replace("^17.0.0", "^18").replace("17.0.2", "18").replace("~17.0.1", "~18")
    )
    assert w.now() == root
    assert done.changes == (
        "react ^17.0.0 -> ^18 (pnpm-workspace.yaml)",
        "react-dom 17.0.2 -> 18 (pnpm-workspace.yaml)",
        "@types/react ~17.0.1 -> ~18 (pnpm-workspace.yaml)",
    )


def test_a_catalog_is_checked_in_each_place_and_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = manifest(workspaces=["packages/*"], dependencies={"react": "catalog:"})
    package = json.dumps({"name": "a", "peerDependencies": {"react": "catalog:"}})
    files = {
        "packages/a/package.json": package,
        ".yarnrc.yml": "catalog:\n  react: ^17.0.0\n",
        **BERRY,
    }
    first = gave(root={"react": "18.3.1"}, a={"react": "18.3.1"})
    second = gave(root={"react": "18.2.0"}, a={"react": "18.2.0"})
    w = world(monkeypatch, root, first, second, **files)
    done = w.run(spec("18.2"))
    assert w.ws.files[".yarnrc.yml"].data == b"catalog:\n  react: '18.2'\n"
    assert any("is a peer range too" in warning for warning in done.warnings)


@pytest.mark.parametrize(
    "text", ["catalog: {react: &r ^17.0.0, x: *r}", "catalog: {react: npm:preact@10}", "a: [", ""]
)
def test_a_catalog_that_cannot_be_edited_is_refused(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    root = manifest(dependencies={"react": "catalog:"})
    w = world(monkeypatch, root, **{**PNPM, "pnpm-workspace.yaml": text})
    with pytest.raises(InputError, match="it cannot be bumped"):
        w.run(spec("18"))
    assert w.installs == []


def test_catalogs_read_only_what_is_a_table_of_ranges() -> None:
    text = "catalog: {a: 1.10, b: [x], [c]: 1}\ncatalogs: {x: 1, y: {a: '2'}}\n"
    assert {key: e.value for key, e in catalogs.read(text).items()} == {
        ("default", "a"): "1.10",
        ("y", "a"): "2",
    }
    assert catalogs.read("[" * 100_000) == {}
    changed = catalogs.set_ranges(text, {("default", "a"): "2", ("y", "a"): "^3"})
    assert changed == text.replace("1.10", "'2'").replace("a: '2'}}", "a: '^3'}}")
