"""P3-06 (FR-16, US-4, §9.5): what the workspace holds becomes commits of the host's mirror.

Real git, a real mirror and a real workspace throughout. What the sandbox can do to hide a
change is done for real, with the sandbox's own `.git` in the workspace.
"""

from __future__ import annotations

import asyncio
import io
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from git_repos import commit, git, make_repo, object_id, raw_commit

from mpilot.config import IntakeSettings
from mpilot.core import spawn
from mpilot.core.errors import SnapshotError
from mpilot.core.types import RunStatus as S
from mpilot.models.artifacts import ArtifactRules, ChangeKind, FileBlob, WorkspaceDiff
from mpilot.policy.test_files import D2Classifier
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.vcs import mirror as mirror_module
from mpilot.vcs import patch as patch_module
from mpilot.vcs.base import Mirror, attempt_ref, phase_rank, phase_ref
from mpilot.vcs.git import GitError
from mpilot.vcs.git import git as host_git
from mpilot.vcs.intake import intake
from mpilot.vcs.mirror import (
    BASE_REF,
    HostMirror,
    UnreadableTreeError,
    artifact_dirs,
    ignored_test_files,
)
from mpilot.vcs.patch import read_hunks

BUMP, CODEMODS = phase_ref(S.BUMPED), phase_ref(S.CODEMODS_APPLIED)
FILES: dict[str, str | bytes] = {
    "app.py": "".join(f"line {i}\n" for i in range(20)),
    "conftest.py": "",
    "docs/a b.txt": "same\n",
    "docs/é.txt": "same\n",
    ".gitignore": "*.log\n",
}


class Run:
    """A mirror of a repository, and the workspace checked out from it."""

    def __init__(self, repo: Path, tmp: Path) -> None:
        settings = IntakeSettings()
        taken = asyncio.run(intake(str(repo), tmp / "run", ref=None, settings=settings))
        self.mirror: HostMirror = taken.mirror
        self.base = taken.base_sha
        self.root = tmp / "run" / "workspace"
        self.root.mkdir()
        self.ws = HostWorkspace(self.root)
        self.ws.replace_tree(self.mirror.read_tree(BASE_REF))

    @property
    def rules(self) -> ArtifactRules:
        paths = self.mirror.tree_reader(self.base).paths()
        return self.mirror.artifact_rules(artifact_dirs(paths))

    def write(self, path: str, data: str | bytes) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data.encode() if isinstance(data, str) else data)

    def snap(self, ref: str = BUMP) -> str:
        return self.mirror.snapshot(ref, self.ws, self.rules).commit

    def diff(self) -> WorkspaceDiff:
        return self.mirror.diff(self.base, self.snap())

    def changed(self) -> dict[str, str]:
        return {f.path: f.kind.value for f in self.diff().files}


@pytest.fixture
def run(tmp_path: Path) -> Run:
    repo = make_repo(tmp_path / "source")
    commit(repo, FILES)
    return Run(repo, tmp_path)


def test_conformance(run: Run) -> None:
    assert isinstance(run.mirror, Mirror)


# ---------------------------------------------------------------- the snapshot is the walk


def test_the_commit_holds_exactly_the_walked_tree(run: Run) -> None:
    run.write("app.py", "changed\n")
    run.write('new "dir"/a\tb.bin', b"\0\xff")
    run.write("new\nline.txt", "x")
    run.write("empty", "")
    run.write("tool.sh", "#!/bin/sh\n")
    (run.root / "tool.sh").chmod(0o755)
    (run.root / "link").symlink_to("../../outside")
    (run.root / "conftest.py").unlink()
    info = run.mirror.snapshot(BUMP, run.ws, run.rules)
    walked = run.ws.walk_tree(run.rules)
    assert run.mirror.tree_reader(info.commit).snapshot() == walked
    assert info.tree_digest == walked.digest()
    assert (info.ref, run.mirror.resolve(BUMP)) == (BUMP, info.commit)
    assert {"link", "tool.sh", 'new "dir"/a\tb.bin', "new\nline.txt"} <= walked.entries.keys()
    assert walked.entries["link"].mode == "120000"
    assert walked.entries["tool.sh"].mode == "100755"
    assert git(run.mirror.path, "fsck", "--strict") == ""


def test_an_empty_workspace_is_an_empty_tree(run: Run) -> None:
    run.ws.clear()
    assert run.mirror.tree_reader(run.snap()).snapshot().entries == {}
    assert set(run.changed().values()) == {"deleted"}


@pytest.mark.parametrize("ref", [BUMP, CODEMODS, attempt_ref(7)])
def test_a_restore_from_a_snapshot_gives_the_tree_back(run: Run, ref: str) -> None:
    run.write("src/new.py", "x = 1\n")
    (run.root / "link").symlink_to("app.py")
    run.snap(ref)
    want = run.ws.walk_tree(ArtifactRules())
    run.write("src/new.py", "broken")
    run.write("junk", "x")
    (run.root / "app.py").unlink()
    assert run.ws.replace_tree(run.mirror.read_tree(ref)) == want
    # as another process would, after a crash
    again = HostMirror.open(run.mirror.path, run.base)
    assert run.ws.replace_tree(again.read_tree(ref)) == want


def test_a_snapshot_can_be_taken_again(run: Run) -> None:
    first = run.snap()
    run.write("app.py", "later")
    second = run.snap()
    assert first != second
    assert run.mirror.resolve(BUMP) == second


@pytest.mark.parametrize(
    "ref", [BASE_REF, "refs/heads/main", "refs/mpilot/attempt/0", "refs/mpilot/x", "HEAD"]
)
def test_only_snapshot_refs_are_written(run: Run, ref: str) -> None:
    with pytest.raises(ValueError, match="not a snapshot ref"):
        run.snap(ref)
    assert run.mirror.resolve(BASE_REF) == run.base


def test_only_new_contents_are_read_again(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[str] = []
    real = HostWorkspace.read_blob

    def spy(self: HostWorkspace, rel: str, *, max_bytes: int) -> FileBlob:
        read.append(rel)
        return real(self, rel, max_bytes=max_bytes)

    monkeypatch.setattr(HostWorkspace, "read_blob", spy)
    run.write("one.py", "1")
    run.snap(attempt_ref(1))
    run.write("two.py", "2")
    run.write("moved/app.py", FILES["app.py"])
    run.snap(attempt_ref(2))
    assert read == ["one.py", "two.py"]


def test_many_files_go_in_batches(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mirror_module, "_BATCH_FILES", 3)
    monkeypatch.setattr(mirror_module, "_BATCH_BYTES", 10)
    for i in range(8):
        run.write(f"f{i}", f"{i}")
    run.write("a-large", "x" * 50)
    sizes: list[int] = []
    real = HostMirror._write_blobs

    def spy(self: HostMirror, blobs: Any) -> dict[str, str]:
        sizes.append(len(blobs))
        return real(self, blobs)

    monkeypatch.setattr(HostMirror, "_write_blobs", spy)
    assert run.mirror.tree_reader(run.snap()).snapshot() == run.ws.walk_tree(run.rules)
    assert sizes == [1, 3, 3, 2]


def test_old_trees_do_not_pile_up_in_memory(run: Run) -> None:
    for n in range(1, 9):
        run.write("n", str(n))
        run.snap(attempt_ref(n))
    kept = run.mirror._readers
    assert len(kept) == mirror_module._KEPT_READERS
    assert run.base in kept


# ---------------------------------------------------------------- what cannot be held is refused


@pytest.mark.parametrize("name", [".GIT/config", "x/.Git/hooks/h", "git~1", ".g\u200cit/config"])
def test_a_name_git_would_leave_out_is_refused(run: Run, name: str) -> None:
    """`git update-index` ignores these and reports success."""
    run.write(name, "x")
    with pytest.raises(SnapshotError, match="does not take"):
        run.snap()
    with pytest.raises(GitError):
        run.mirror.resolve(BUMP)


def test_a_file_too_large_to_push_is_refused(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mirror_module, "MAX_BLOB_BYTES", 10)
    run.write("large", "x" * 11)
    with pytest.raises(SnapshotError, match="large"):
        run.snap()


def test_too_many_files_are_not_the_users_error(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    run.mirror.tree_reader(run.base).snapshot()
    monkeypatch.setattr(mirror_module, "MAX_PATHS", 20)
    for i in range(21):
        run.write(f"many/{i}", "x")
    with pytest.raises(SnapshotError, match="more than 20 files"):
        run.snap()
    shutil.rmtree(run.root / "many")
    run.snap()  # the refused one leaves nothing behind


def test_a_file_that_changes_between_the_walk_and_the_read_is_refused(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    run.write("a", "walked")
    monkeypatch.setattr(
        HostWorkspace, "read_blob", lambda *_, **__: FileBlob(mode="100644", data=b"other")
    )
    with pytest.raises(SnapshotError, match="changed while"):
        run.snap()


# ---------------------------------------------------------------- hiding tricks (§9.5)


def test_what_sandbox_git_hides_still_shows(run: Run, tmp_path: Path) -> None:
    """skip-worktree, assume-unchanged, `info/exclude`, an external diff and an edited
    `.gitignore`: git in the workspace reports nothing, the host reports everything."""
    root = run.root
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    git(root, "update-index", "--skip-worktree", "app.py")
    git(root, "update-index", "--assume-unchanged", "conftest.py")
    git(root, "config", "diff.external", "/bin/true")
    git(root, "config", "core.attributesFile", str(tmp_path / "attrs"))
    (root / ".git" / "info" / "exclude").write_text("tests/\n.gitignore\n")
    run.write("app.py", "weakened\n")
    run.write("conftest.py", "import pytest\n")
    run.write("tests/conftest.py", "collect_ignore = ['test_a.py']\n")
    assert git(root, "status", "--porcelain") == ""
    run.write(".gitignore", "*.log\nhidden.py\n")
    run.write("hidden.py", "x")
    assert run.changed() == {
        ".gitignore": "modified",
        "app.py": "modified",
        "conftest.py": "modified",
        "hidden.py": "added",
        "tests/conftest.py": "added",
    }


@pytest.mark.parametrize("attributes", ["*.py -diff", "*.py binary", "*.py -text diff=x filter=y"])
def test_a_repositorys_attributes_hide_no_hunk(tmp_path: Path, attributes: str) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a.py": "old\n", ".gitattributes": attributes})
    run = Run(repo, tmp_path)
    git(run.mirror.path, "update-ref", "refs/heads/main", run.base)  # git 2.43 reads HEAD's
    run.write("a.py", "new\r\n")
    [change] = run.diff().files
    assert change.binary is False
    assert [h.text for h in change.hunks] == ["-old\n+new\r\n"]
    assert run.mirror.read_tree(BUMP)["a.py"].data == b"new\r\n"  # no filter, no conversion


def test_a_change_without_its_lines_is_refused(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    run.write("app.py", "changed\n")
    run.write("empty", "")
    head = run.snap()
    monkeypatch.setattr(mirror_module, "read_hunks", lambda out: (out.read(), {})[1])
    with pytest.raises(GitError, match=r"no lines for the change of 'app\.py'"):
        run.mirror.diff(run.base, head)


def test_git_never_sees_the_workspace(run: Run, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = spawn.start

    def spy(argv: Any, **kw: Any) -> Any:
        calls.append(" ".join([*argv, str(kw.get("cwd")), *kw["env"].values()]))
        return real(argv, **kw)

    monkeypatch.setattr(spawn, "start", spy)
    run.write("app.py", "x\n")
    run.write("tests/test_a.py", "x\n")
    head = run.snap()
    run.mirror.diff(run.base, head)
    run.mirror.build_phase_commits([BUMP])
    assert len(calls) > 5
    assert not [c for c in calls if str(run.root) in c]


# ---------------------------------------------------------------- what is left out


def test_installs_caches_and_ignored_files_are_left_out(run: Run) -> None:
    for path in (
        "node_modules/x/index.js",
        "packages/a/node_modules/x/index.js",
        ".venv/lib/x.py",
        "venv/lib/x.py",
        "src/__pycache__/a.cpython-312.pyc",
        ".pytest_cache/v/x",
        "dist/app.js",
        "coverage/lcov.info",
        "src/shop.egg-info/PKG-INFO",
        ".coverage",
        "debug.log",
    ):
        run.write(path, "x")
    assert run.changed() == {}


def test_a_tracked_file_is_never_left_out(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    tracked = ["keep.log", "node_modules/ours/a.js", "gen/kept.py", "lib/x.pyc"]
    (repo / ".gitignore").write_text("*.log\ngen/\n")
    for path in tracked:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("old\n")
    git(repo, "add", "-f", ".gitignore", *tracked)
    git(repo, "commit", "-qm", "x")
    run = Run(repo, tmp_path)
    for path in tracked:
        run.write(path, "new\n")
    run.write("gen/other.py", "x")
    run.write("node_modules/theirs/a.js", "x")
    assert run.changed() == dict.fromkeys(tracked, "modified")
    (run.root / "keep.log").unlink()
    assert run.changed()["keep.log"] == "deleted"


def test_a_build_folder_with_sources_in_it_is_not_left_out(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"build/webpack.config.js": "x", "src/venv/a.py": "x"})
    run = Run(repo, tmp_path)
    run.write("build/webpack.common.js", "x")
    run.write("src/venv/b.py", "x")
    run.write("dist/a.js", "x")
    assert run.changed() == {"build/webpack.common.js": "added", "src/venv/b.py": "added"}


def test_gitignore_files_are_read_as_git_reads_them(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    (tmp_path / "ignore").write_text("*.txt\n")
    (repo / "linked").mkdir()
    (repo / "linked" / ".gitignore").symlink_to("../patterns")
    commit(
        repo,
        {
            ".gitignore": "\ufeff*.one\r\n# *.no\n\n*.two  \n\\#x\n*.three".encode()
            + b"\n\xff\xfe\n",
            "sub/.gitignore": "/only\n!kept.one\n",
            "sub/deep/a": "",
            "patterns": "*\n",
        },
    )
    run = Run(repo, tmp_path)
    made = ["a.one", "a.two", "a.three", "#x", "a.no", "sub/kept.one", "sub/only", "sub/deep/only"]
    for path in [*made, "linked/b"]:
        run.write(path, "x")
    git(run.root, "init", "-q")
    by_git = git(run.root, "ls-files", "-o", "-c", "--exclude-standard").splitlines()
    walked = run.ws.walk_tree(run.rules).entries.keys()
    assert sorted(walked) == sorted(by_git)
    assert {"a.no", "sub/kept.one", "sub/deep/only", "linked/b"} <= walked
    assert not {"a.one", "a.two", "a.three", "#x", "sub/only"} & walked


def test_a_test_file_the_base_commit_ignores_is_reported(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {".gitignore": "conftest.py\nout/\ntmp_*\n", "app.py": "x"})
    run = Run(repo, tmp_path)
    for path in ("conftest.py", "out/test_x.py", "tmp_notes", "tests/test_y.py"):
        run.write(path, "x")
    run.write("dist/conftest.py", "x")
    run.write("node_modules/jest/test/a.test.js", "x")
    assert run.changed() == {"tests/test_y.py": "added"}
    classifier = D2Classifier()
    found = ignored_test_files(run.ws, run.rules, classifier)
    assert found == ("conftest.py", "dist/conftest.py", "out/test_x.py")


@pytest.mark.parametrize(("limit", "used"), [("MAX_IGNORE_BYTES", 24), ("MAX_IGNORE_LINES", 16)])
def test_endless_gitignore_files_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, used: int
) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a/.gitignore": "x\n" * 6, "b/.gitignore": "y\n" * 6})
    run = Run(repo, tmp_path)
    monkeypatch.setattr(mirror_module, limit, used)
    assert run.rules.gitignore[-1] == ("b", "y")  # 12 lines, and 4 fixed ones
    monkeypatch.setattr(mirror_module, limit, used - 1)
    with pytest.raises(UnreadableTreeError, match="too large"):
        _ = run.rules


def test_a_line_that_is_not_utf8_leaves_more_in_the_diff(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a/.gitignore": b"x\n!\xff\n", "b/.gitignore": b"\xff\n*.log\n"})
    run = Run(repo, tmp_path)
    for path in ("a/x", "b/x", "b/x.log"):
        run.write(path, "x")
    assert run.changed() == {"a/x": "added", "b/x": "added"}


# ---------------------------------------------------------------- submodules


@pytest.fixture
def with_submodule(tmp_path: Path) -> Run:
    repo = make_repo(tmp_path / "source")
    blob = object_id(repo, "blob", b"x\n")
    entries = [("100644", b"a", blob), ("160000", b"lib", "1" * 40)]
    raw_commit(repo, entries)
    return Run(repo, tmp_path)


def test_submodules_are_carried_over(with_submodule: Run) -> None:
    run = with_submodule
    run.write("a", "y\n")
    head = run.snap()
    assert run.changed() == {"a": "modified"}
    top = run.mirror.build_phase_commits([BUMP])
    for made in (head, top):
        listed = git(run.mirror.path, "ls-tree", made)
        assert f"160000 commit {'1' * 40}\tlib" in listed


@pytest.mark.parametrize("path", ["lib", "lib/a.py", "lib/deep/a.py"])
def test_a_file_in_a_submodule_is_refused(with_submodule: Run, path: str) -> None:
    with_submodule.write(path, "x")
    with pytest.raises(SnapshotError, match="in the submodule 'lib'"):
        with_submodule.snap()


def test_a_name_that_starts_like_a_submodule_is_fine(with_submodule: Run) -> None:
    with_submodule.write("lib.py", "x")
    assert with_submodule.changed() == {"lib.py": "added"}


# ---------------------------------------------------------------- the diff


def test_the_diff_says_what_changed_and_how(run: Run) -> None:
    lines = str(FILES["app.py"]).splitlines(keepends=True)
    run.write("app.py", "".join(["first\n", *lines[1:15], *lines[16:]]))
    run.write("new.py", "a\nb")
    run.write("blank", "")
    (run.root / "docs/a b.txt").unlink()
    (run.root / "docs/é.txt").chmod(0o755)
    diff = run.diff()
    assert (diff.base, diff.target) == (run.base, run.mirror.resolve(BUMP))
    assert diff.target_digest == run.ws.walk_tree(run.rules).digest()
    by_path = {f.path: f for f in diff.files}
    assert list(by_path) == ["app.py", "blank", "docs/a b.txt", "docs/é.txt", "new.py"]
    top, bottom = by_path["app.py"].hunks
    assert (top.old_start, top.old_lines, top.new_start, top.new_lines) == (1, 4, 1, 4)
    assert top.text == "-line 0\n+first\n line 1\n line 2\n line 3\n"
    assert (bottom.old_start, bottom.old_lines, bottom.new_lines) == (13, 7, 6)
    assert "-line 15\n" in bottom.text
    [added] = by_path["new.py"].hunks
    assert (added.old_start, added.old_lines, added.new_start, added.new_lines) == (0, 0, 1, 2)
    assert added.text == "+a\n+b\n\\ No newline at end of file\n"
    assert by_path["docs/a b.txt"].hunks[0].text == "-same\n"
    mode_only = by_path["docs/é.txt"]
    assert (mode_only.kind, mode_only.hunks) == (ChangeKind.MODIFIED, [])
    assert by_path["blank"].hunks == []
    assert not any(f.binary for f in diff.files)


def test_a_line_without_its_newline(run: Run) -> None:
    run.write("n", "a\nb")
    before = run.snap(BUMP)
    run.write("n", "a\nc\n")
    run.write("o", "o\n")
    changed, other = run.mirror.diff(before, run.snap(CODEMODS)).files
    assert changed.hunks[0].text == " a\n-b\n\\ No newline at end of file\n+c\n"
    assert other.hunks[0].text == "+o\n"


def test_a_renamed_file_is_a_deleted_and_an_added_one(run: Run) -> None:
    (run.root / "app.py").rename(run.root / "main.py")
    assert run.changed() == {"app.py": "deleted", "main.py": "added"}


def test_a_file_that_becomes_a_link(run: Run) -> None:
    (run.root / "app.py").unlink()
    (run.root / "app.py").symlink_to("conftest.py")
    [change] = run.diff().files
    assert change.kind is ChangeKind.MODIFIED
    removed, added = change.hunks
    assert (removed.old_lines, removed.new_lines) == (20, 0)
    assert added.text == "+conftest.py\n\\ No newline at end of file\n"


@pytest.mark.parametrize("data", [b"a\0b\n", b"\xe9\n", b"x" * 9000 + b"\0", b"ok\n\xe2\x82"])
def test_what_is_not_text_has_no_hunks(run: Run, data: bytes) -> None:
    run.write("app.py", data)
    [change] = run.diff().files
    assert (change.binary, change.hunks) == (True, [])


def test_no_change_is_an_empty_diff(run: Run) -> None:
    assert run.diff().files == []


def test_content_that_looks_like_a_diff_stays_content(run: Run) -> None:
    zeros, ones = "0" * 40, "1" * 40
    fake = f"diff --git a/x b/x\nindex {zeros}..{ones} 100644\n@@ -1 +1 @@\n-x\n\\ No\n"
    run.write("app.py", fake)
    run.write("z.py", "z\n")
    app, z = run.diff().files
    assert app.hunks[0].new_lines == 5
    assert "+@@ -1 +1 @@\n" in app.hunks[0].text
    assert z.hunks[0].text == "+z\n"


def test_a_diff_that_ends_early_or_never_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    head = f"diff --git a/x b/x\nindex {'1' * 40}..{'2' * 40} 100644\n--- a/x\n+++ b/x\n"
    whole = f"{head}@@ -1,2 +1,2 @@\n a\n-b\n+c\n".encode()
    assert len(read_hunks(io.BytesIO(whole))) == 1
    with pytest.raises(GitError, match="inside a hunk"):
        read_hunks(io.BytesIO(whole[:-3]))
    with pytest.raises(GitError, match="inside a hunk"):
        read_hunks(io.BytesIO(whole.replace(b"-b", b"?b")))
    monkeypatch.setattr(patch_module, "MAX_PATCH_BYTES", len(whole) - 1)
    with pytest.raises(GitError, match="over"):
        read_hunks(io.BytesIO(whole))


# ---------------------------------------------------------------- one commit per phase


def phases(run: Run) -> list[str]:
    run.write("package.json", "2")
    run.snap(BUMP)
    run.write("app.py", "codemod\n")
    run.snap(CODEMODS)
    run.write("app.py", "by hand\n")
    run.write("more.py", "x\n")
    run.snap(attempt_ref(12))
    return [BUMP, CODEMODS, attempt_ref(12)]


def test_one_commit_per_phase(run: Run) -> None:
    refs = phases(run)
    head = run.mirror.build_phase_commits(refs)
    path = run.mirror.path
    made = git(path, "rev-list", "--reverse", f"{run.base}..{head}").splitlines()
    assert len(made) == 3
    assert git(path, "rev-parse", f"{made[0]}^") == run.base
    subjects = git(path, "log", "--reverse", "--format=%s", f"{run.base}..{head}").splitlines()
    assert [s.split(":")[0] for s in subjects] == ["chore(deps)", "refactor", "fix"]
    before = run.base
    for ref, one in zip(refs, made, strict=True):
        between = run.mirror.diff(before, run.mirror.resolve(ref))
        of_commit = run.mirror.diff(git(path, "rev-parse", f"{one}^"), one)
        assert of_commit.files == between.files
        assert of_commit.target_digest == between.target_digest
        before = run.mirror.resolve(ref)
    assert run.mirror.tree_reader(head).snapshot() == run.ws.walk_tree(run.rules)


def test_the_commits_are_by_mpilot_and_by_nobody_real(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_AUTHOR_NAME", "The Owner")
    monkeypatch.setenv("EMAIL", "owner@example.com")
    head = run.mirror.build_phase_commits(phases(run))
    who = git(run.mirror.path, "log", "--format=%an <%ae> %cn <%ce>", f"{run.base}..{head}")
    me = "MigrationPilot <noreply@migrationpilot.invalid>"
    assert set(who.splitlines()) == {f"{me} {me}"}


def test_building_the_commits_again_gives_the_same_ones(run: Run) -> None:
    """After a crash, say: verification and review are about one commit id."""
    refs = phases(run)
    first = run.mirror.build_phase_commits(refs)
    date = git(run.mirror.path, "log", "-1", "--format=%ct", refs[-1])
    assert git(run.mirror.path, "log", "-1", "--format=%at %ct", first) == f"{date} {date}"
    time.sleep(1.1)  # git's dates are whole seconds
    assert HostMirror.open(run.mirror.path, run.base).build_phase_commits(refs) == first


def test_a_base_commit_without_a_date(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, FILES)
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    text = f"tree {tree}\nauthor t <t@example.com>\ncommitter t <t@example.com>\n\nx\n"
    git(repo, "update-ref", "refs/heads/main", object_id(repo, "commit", text.encode()))
    run = Run(repo, tmp_path)
    run.write("app.py", "x\n")
    run.snap()
    assert run.mirror.build_phase_commits([BUMP]) != run.base


def test_a_phase_that_changed_nothing_has_no_commit(run: Run) -> None:
    run.snap(BUMP)
    assert run.mirror.build_phase_commits([BUMP]) == run.base
    run.snap(CODEMODS)
    run.write("a", "x")
    run.snap(attempt_ref(1))
    head = run.mirror.build_phase_commits([BUMP, CODEMODS, attempt_ref(1)])
    assert git(run.mirror.path, "rev-list", "--count", f"{run.base}..{head}") == "1"


def test_only_the_phases_that_changed_something_have_commits(run: Run) -> None:
    run.write("a", "bump")
    run.snap(BUMP)
    run.snap(CODEMODS)  # nothing on top of the bump
    (run.root / "a").unlink()
    run.snap(attempt_ref(1))  # and all of it undone
    head = run.mirror.build_phase_commits([BUMP, CODEMODS, attempt_ref(1)])
    log = git(run.mirror.path, "log", "--format=%s", f"{run.base}..{head}").splitlines()
    assert [line.split(":")[0] for line in log] == ["fix", "chore(deps)"]


def test_a_snapshot_is_on_the_disk_before_it_has_its_name(
    run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    done: list[str] = []
    real_git, real_sync = mirror_module.git, mirror_module._sync

    def spy(*args: str, **kw: Any) -> bytes:
        done.append(args[0])
        return real_git(*args, **kw)

    def sync(folder: Path) -> None:
        done.append("sync")
        real_sync(folder)

    monkeypatch.setattr(mirror_module, "git", spy)
    monkeypatch.setattr(mirror_module, "_sync", sync)
    run.write("a", "x")
    run.snap()
    assert done[-3:] == ["sync", "update-ref", "sync"]
    done.clear()
    run.mirror.build_phase_commits([BUMP])
    assert done[-2:] == ["commit-tree", "sync"]


@pytest.mark.parametrize(
    "refs",
    [[], [CODEMODS, BUMP], [BUMP, BUMP], [attempt_ref(1), attempt_ref(2)], [BASE_REF, BUMP]],
)
def test_refs_that_are_not_phases_in_order_are_refused(run: Run, refs: list[str]) -> None:
    with pytest.raises(ValueError, match="snapshot"):
        run.mirror.build_phase_commits(refs)


def test_phase_ranks() -> None:
    assert [phase_rank(r) for r in (BUMP, CODEMODS, attempt_ref(3))] == [0, 1, 2]


def test_git_is_given_only_named_variables(run: Run) -> None:
    with pytest.raises(ValueError, match="GIT_DIR"):
        host_git("version", env={"GIT_DIR": "/x"})


def test_a_sha256_repository(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source", "--object-format=sha256")
    commit(repo, {"a": "1\n"})
    run = Run(repo, tmp_path)
    run.write("a", "2\n")
    run.write("b", "x\n")
    assert run.changed() == {"a": "modified", "b": "added"}
    assert len(run.mirror.build_phase_commits([BUMP])) == 64


YARN_MADE = (
    *(".yarn/cache/a.zip", ".yarn/unplugged/b/x.js", ".yarn/install-state.gz"),
    *(".pnp.cjs", ".pnp.loader.mjs"),
)


@pytest.mark.parametrize(
    ("tracked", "added"),
    [
        ({"yarn.lock": ""}, set()),
        ({"yarn.lock": "", ".yarn/cache/old.zip": "x"}, {".yarn/cache/a.zip"}),
        ({".yarnrc.yml": "", ".pnp.cjs": "x"}, {".pnp.loader.mjs"}),
        ({"yarn.lock": "", ".gitignore": "!.yarn/cache\n"}, {".yarn/cache/a.zip"}),
        ({"package-lock.json": ""}, {*YARN_MADE}),
    ],
    ids=["nothing of it", "the cache", "Plug'n'Play", "wanted by .gitignore", "no yarn"],
)
def test_what_yarn_makes_is_left_out_unless_the_repository_has_it(
    tmp_path: Path, tracked: dict[str, str], added: set[str]
) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"app.py": "x", **tracked})
    run = Run(repo, tmp_path)
    for path in (*YARN_MADE, ".yarn/releases/yarn-4.cjs", "packages/a/.pnp.cjs"):
        run.write(path, "made")
    found = {path for path, kind in run.changed().items() if kind == "added"}
    assert found == added | {".yarn/releases/yarn-4.cjs", "packages/a/.pnp.cjs"}
