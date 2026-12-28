"""P3-03 (FR-2, §9.5; A2, D8): a repository becomes the run's mirror, and none of it runs.

Real git throughout. GitHub's API is answered by `respx`; the one test that clones from the
real GitHub is marked `network`.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from git_repos import GIT, commit, commit_tree, env, git, make_repo, object_id, raw_commit

from mpilot.config import IntakeSettings
from mpilot.core.errors import InputError
from mpilot.models.artifacts import ArtifactRules
from mpilot.policy.gate import TreeReader
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.vcs import git as host_git
from mpilot.vcs import intake as intake_module
from mpilot.vcs import mirror as mirror_module
from mpilot.vcs.base import RepoRef
from mpilot.vcs.git import GitError
from mpilot.vcs.github import GitHubError
from mpilot.vcs.intake import (
    IntakeError,
    IntakeResult,
    RepoTooLargeError,
    intake,
    parse_repo,
)
from mpilot.vcs.mirror import BASE_REF, HostMirror, UnreadableTreeError

API = "https://api.github.com/repos"


def take(repo: Path | str, run_dir: Path, ref: str | None = None, **settings: int) -> IntakeResult:
    return asyncio.run(intake(str(repo), run_dir, ref=ref, settings=IntakeSettings(**settings)))


def nothing_left(run_dir: Path) -> bool:
    return not run_dir.exists() or list(run_dir.iterdir()) == []


@pytest.fixture
def source(tmp_path: Path) -> Path:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"README.md": "one\n"})
    commit(repo, {"src/app.py": "print()\n", "run.sh": "#!/bin/sh\n"})
    return repo


# ---------------------------------------------------------------- the mirror


def test_a_local_folder_becomes_a_bare_mirror_at_its_head(source: Path, tmp_path: Path) -> None:
    head = git(source, "rev-parse", "HEAD")
    git(source, "tag", "-a", "v1", "-m", "t")
    git(source, "branch", "other")
    result = take(source, tmp_path / "runs" / "r1")
    assert result.base_sha == head
    assert result.mirror.path == tmp_path / "runs" / "r1" / "mirror"
    assert result.mirror.resolve(BASE_REF) == head
    assert git(result.mirror.path, "rev-parse", "--is-bare-repository") == "true"
    assert git(result.mirror.path, "for-each-ref", "--format=%(refname)") == BASE_REF
    assert not (result.mirror.path / "hooks").exists()
    assert [p.name for p in (tmp_path / "runs" / "r1").iterdir()] == ["mirror"]
    assert (result.repo, result.default_branch) == (None, "main")
    # Not a borrower: it must stay whole when the source goes away.
    assert not (result.mirror.path / "objects" / "info" / "alternates").exists()
    assert "source" not in (result.mirror.path / "config").read_text()


def test_the_mirror_reads_the_same_tree_as_a_workspace_built_from_it(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    (repo / "link").symlink_to("../outside")
    (repo / "x.sh").write_text("#!/bin/sh\n")
    (repo / "x.sh").chmod(0o755)
    files: dict[str, str | bytes] = {
        "a.txt": "same",
        "b/c d.txt": "same",
        "b/é.txt": "é",
        "empty": "",
        "bin": b"\x00\xff" * 1000,
        "big": b"0123456789" * 300_000,
    }
    commit(repo, files)
    result = take(repo, tmp_path / "run")
    reader = result.mirror.tree_reader(result.base_sha)
    assert isinstance(reader, TreeReader)
    assert reader.commit == result.base_sha
    assert reader.paths() == {*files, "link", "x.sh"}
    entry = reader.snapshot().entries["link"]
    assert (entry.mode, entry.sha256) == ("120000", hashlib.sha256(b"../outside").hexdigest())
    (tmp_path / "ws").mkdir()
    ws = HostWorkspace(tmp_path / "ws")
    walked = ws.replace_tree(result.mirror.read_tree(BASE_REF))
    assert walked == reader.snapshot() == ws.walk_tree(ArtifactRules())
    assert walked.entries["x.sh"].mode == "100755"


def test_read_text_gives_none_for_what_is_not_text(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    (repo / "link").symlink_to("ok")
    big = "x" * (mirror_module.MAX_TEXT_BYTES + 1)
    commit(repo, {"ok": "é\n", "nul": "a\0b", "latin": b"\xe9", "big": big, "fits": big[1:]})
    result = take(repo, tmp_path / "run")
    reader = result.mirror.tree_reader(result.base_sha)
    assert reader.read_text("ok") == "é\n"
    assert reader.read_text("fits") == big[1:]
    assert [reader.read_text(p) for p in ("link", "nul", "latin", "big", "absent")] == [None] * 5


def test_an_empty_commit_is_an_empty_tree(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {})
    result = take(repo, tmp_path / "run")
    assert result.mirror.tree_reader(result.base_sha).snapshot().entries == {}
    assert result.mirror.read_tree(BASE_REF) == {}


@pytest.mark.parametrize(("depth", "expected"), [(None, 50), (3, 3), (100, 60)])
def test_history_is_at_most_clone_depth(tmp_path: Path, depth: int | None, expected: int) -> None:
    repo = make_repo(tmp_path / "source")
    stream = "".join(
        f"commit refs/heads/main\ncommitter t <t@example.com> {i} +0000\ndata 1\nx\n"
        for i in range(1, 61)
    )
    git(repo, "fast-import", "--quiet", stdin=stream.encode())
    result = take(repo, tmp_path / "run", **({"clone_depth": depth} if depth else {}))
    assert int(git(result.mirror.path, "rev-list", "--count", BASE_REF)) == expected


def test_a_mirror_is_opened_again_only_at_its_own_base(source: Path, tmp_path: Path) -> None:
    result = take(source, tmp_path / "run")
    again = HostMirror.open(result.mirror.path, result.base_sha)
    assert again.tree_reader(again.base_sha).paths() == {"README.md", "src/app.py", "run.sh"}
    with pytest.raises(GitError, match="was not made from"):
        HostMirror.open(result.mirror.path, git(source, "rev-parse", "HEAD~1"))
    with pytest.raises(GitError):
        HostMirror.open(tmp_path, result.base_sha)


@pytest.mark.parametrize("ref", ["HEAD", "main", "--all", "refs/heads/main", "refs/mpilot/../x"])
def test_the_mirror_resolves_only_its_own_refs(source: Path, tmp_path: Path, ref: str) -> None:
    mirror = take(source, tmp_path / "run").mirror
    with pytest.raises(ValueError, match="not a mirror ref"):
        mirror.resolve(ref)


def test_a_tree_reader_needs_a_commit_id(source: Path, tmp_path: Path) -> None:
    mirror = take(source, tmp_path / "run").mirror
    with pytest.raises(ValueError, match="not a commit id"):
        mirror.tree_reader(BASE_REF)
    with pytest.raises(GitError):
        mirror.tree_reader("0" * 40)


def test_a_damaged_mirror_is_an_error_not_a_smaller_tree(source: Path, tmp_path: Path) -> None:
    result = take(source, tmp_path / "run")
    for pack in (result.mirror.path / "objects").rglob("*.pack"):
        git(result.mirror.path, "unpack-objects", "-q", stdin=pack.read_bytes())
        pack.with_suffix(".idx").unlink()
        pack.unlink()
    for loose in (result.mirror.path / "objects").glob("??/*"):
        loose.chmod(0o600)
    blob = git(source, "rev-parse", "HEAD:README.md")
    (result.mirror.path / "objects" / blob[:2] / blob[2:]).unlink()
    for action in (
        lambda: HostMirror(result.mirror.path, result.base_sha).read_tree(BASE_REF),
        lambda: (
            HostMirror(result.mirror.path, result.base_sha).tree_reader(result.base_sha).snapshot()
        ),
    ):
        with pytest.raises(GitError):
            action()


# ---------------------------------------------------------------- which commit


def test_a_branch_tag_or_commit_can_be_asked_for(source: Path, tmp_path: Path) -> None:
    first = git(source, "rev-parse", "HEAD~1")
    git(source, "branch", "old/line", first)
    git(source, "tag", "-a", "v1", "-m", "t", first)
    git(source, "tag", "light", first)
    git(source, "pack-refs", "--all")
    for i, ref in enumerate(("old/line", "refs/heads/old/line", "v1", "light", first)):
        result = take(source, tmp_path / f"run{i}", ref=ref)
        assert result.base_sha == first
        assert result.mirror.resolve(BASE_REF) == first
        assert git(result.mirror.path, "cat-file", "-t", BASE_REF) == "commit"


def test_a_detached_head_and_a_shallow_source_work(source: Path, tmp_path: Path) -> None:
    git(source, "checkout", "-q", "--detach", "HEAD~1")
    detached = take(source, tmp_path / "run1")
    assert detached.base_sha == git(source, "rev-parse", "HEAD")
    assert detached.default_branch is None
    git(tmp_path, "clone", "-q", "--depth=1", "-b", "main", source.as_uri(), "shallow")
    shallow = take(tmp_path / "shallow", tmp_path / "run2")
    assert shallow.base_sha == git(source, "rev-parse", "main")
    assert git(shallow.mirror.path, "rev-list", "--count", BASE_REF) == "1"


def test_a_sha256_repository_works(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source", "--object-format=sha256")
    head = commit(repo, {"a": "x"})
    result = take(repo, tmp_path / "run")
    assert (result.base_sha, len(head)) == (head, 64)
    assert result.mirror.tree_reader(head).read_text("a") == "x"


@pytest.mark.parametrize("ref", ["nope", "abc1234", "0" * 40, "HEAD^{tree}"])
def test_a_ref_that_is_not_there_exits_2(source: Path, tmp_path: Path, ref: str) -> None:
    with pytest.raises(InputError):
        take(source, tmp_path / "run", ref=ref)
    assert nothing_left(tmp_path / "run")


def test_a_tag_on_something_other_than_a_commit_exits_2(source: Path, tmp_path: Path) -> None:
    git(source, "tag", "blob", "HEAD:README.md")
    with pytest.raises(InputError, match="not a commit"):
        take(source, tmp_path / "run", ref="blob")
    assert nothing_left(tmp_path / "run")


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "--upload-pack=touch x",
        "-x",
        "+main",
        "main:refs/heads/x",
        "a b",
        "a..b",
        "a*",
        "x\n",
        "a@{1}",
        "/a",
        "a/",
        "a.lock",
        "a/.b",
        "x" * 251,
    ],
)
def test_what_cannot_be_a_ref_never_reaches_git(
    source: Path, tmp_path: Path, ref: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_git.spawn, "run", lambda *a, **k: pytest.fail("git was started"))
    with pytest.raises(InputError, match="not a branch, tag or commit"):
        take(source, tmp_path / "run", ref=ref)


def test_an_empty_repository_exits_2(tmp_path: Path) -> None:
    with pytest.raises(InputError):
        take(make_repo(tmp_path / "source"), tmp_path / "run")
    assert nothing_left(tmp_path / "run")


# ---------------------------------------------------------------- nothing in it runs


@pytest.fixture
def hostile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    """A repository, and a user's git settings, in which everything that can name a command
    names `canary`. Returns the repository, the home folder and the canary's log."""
    log = tmp_path / "ran.log"
    canary = tmp_path / "canary"
    canary.write_text(f'#!/bin/sh\necho "$0 $*" >> "{log}"\ncat\n')
    canary.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    for name in (
        "post-checkout",
        "reference-transaction",
        "post-index-change",
        "fsmonitor-watchman",
        "pre-auto-gc",
        "post-update",
    ):
        (hooks / name).symlink_to(canary)
    template = tmp_path / "template"
    template.mkdir()
    (template / "hooks").symlink_to(hooks)

    library = make_repo(tmp_path / "library")
    commit(library, {"lib.txt": "lib"})
    repo = make_repo(tmp_path / "source")
    git(repo, "submodule", "--quiet", "add", library.as_uri(), "vendor/lib")
    pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:" + "0" * 64 + "\nsize 9\n"
    commit(
        repo,
        {"data.bin": pointer, "sub/.gitattributes": "", ".gitattributes": "*.bin filter=lfs\n"},
    )

    settings = f"""
[core]
    hooksPath = {hooks}
    fsmonitor = {canary}
    sshCommand = {canary}
    alternateRefsCommand = {canary}
[init]
    templateDir = {template}
[filter "lfs"]
    smudge = {canary} smudge
    process = {canary} process
    required = true
[credential]
    helper = {canary}
[uploadpack]
    packObjectsHook = {canary}
[protocol]
    allow = always
"""
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(settings)
    with (repo / ".git" / "config").open("a") as config:
        config.write(settings)
        config.write(
            f'[remote "x"]\n\turl = ext::{canary}\n\tpromisor = true\n\tuploadpack = {canary}\n'
        )
    for hook in hooks.iterdir():
        target = repo / ".git" / "hooks" / hook.name
        target.parent.mkdir(exist_ok=True)
        target.unlink(missing_ok=True)
        target.symlink_to(canary)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_SSH_COMMAND", str(canary))
    monkeypatch.setenv("GIT_ASKPASS", str(canary))
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(canary))
    log.unlink(missing_ok=True)
    return repo, home, log


def test_hooks_submodules_and_lfs_filters_never_run(
    hostile: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    repo, home, log = hostile
    result = take(repo, tmp_path / "run")
    reader = result.mirror.tree_reader(result.base_sha)
    assert reader.snapshot().entries.keys() == {
        ".gitattributes",
        ".gitmodules",
        "data.bin",
        "sub/.gitattributes",
    }
    assert "git-lfs" in (reader.read_text("data.bin") or "")  # the pointer, as committed
    assert reader.submodules == ("vendor/lib",)
    assert not (result.mirror.path / "modules").exists()
    assert any("submodules are not fetched" in w and "vendor/lib" in w for w in result.warnings)
    assert any("LFS" in w for w in result.warnings)
    assert not log.exists(), log.read_text()

    # The control: a plain clone with the same settings does run them.
    subprocess.run(  # noqa: S603  (fixed argv, test only)
        [GIT, "clone", "-q", "--recurse-submodules", str(repo), str(tmp_path / "plain")],
        env=env(home),
        capture_output=True,
        check=False,
    )
    ran = log.read_text()
    assert "hooks/" in ran
    assert "canary process" in ran or "canary smudge" in ran


def test_a_missing_object_is_not_fetched_from_where_the_folder_says(
    hostile: tuple[Path, Path, Path], tmp_path: Path
) -> None:
    """A partial clone fetches missing objects lazily, with the command its config names."""
    repo, _, log = hostile
    blob = git(repo, "rev-parse", "HEAD:data.bin")
    log.unlink(missing_ok=True)
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    with pytest.raises(IntakeError, match="cannot fetch"):
        take(repo, tmp_path / "run")
    assert not log.exists(), log.read_text()
    assert nothing_left(tmp_path / "run")


def test_git_never_opens_the_folder(source: Path, tmp_path: Path, monkeypatch: Any) -> None:
    """The folder's path reaches git only as borrowed objects, never as an argument or cwd."""
    calls: list[tuple[list[str], dict[str, Any]]] = []
    real = host_git.spawn.run

    def record(argv: list[str], **kw: Any) -> Any:
        calls.append((list(argv), kw))
        return real(argv, **kw)

    monkeypatch.setattr(host_git.spawn, "run", record)
    take(source, tmp_path / "run")
    assert len(calls) > 3
    for argv, kw in calls:
        assert not any(str(source) in part for part in argv)
        assert str(source) not in str(kw.get("cwd"))
        assert not any(str(source) in value for value in kw["env"].values())


def test_the_folder_is_left_as_it_was(source: Path, tmp_path: Path) -> None:
    (source / "README.md").write_text("changed, not committed\n")
    (source / "new.txt").write_text("new")

    def state() -> dict[str, tuple[int, int]]:
        found = {}
        for path in sorted(source.rglob("*")):
            st = path.lstat()
            found[str(path)] = (st.st_mtime_ns, st.st_size)
        return found

    before = state()
    result = take(source, tmp_path / "run")
    assert state() == before
    reader = result.mirror.tree_reader(result.base_sha)
    assert reader.read_text("README.md") == "one\n"
    assert "new.txt" not in reader.paths()
    assert any("uncommitted changes are not included" in w for w in result.warnings)


@pytest.mark.parametrize("packed", [False, True])
def test_replaced_objects_are_not_what_is_read(source: Path, tmp_path: Path, packed: bool) -> None:
    head, first = git(source, "rev-parse", "HEAD"), git(source, "rev-parse", "HEAD~1")
    git(source, "replace", head, first)
    if packed:
        git(source, "pack-refs", "--all")
    result = take(source, tmp_path / "run")
    assert result.base_sha == head
    assert "src/app.py" in result.mirror.tree_reader(head).paths()


def test_no_transport_unless_the_call_names_it(source: Path, tmp_path: Path) -> None:
    dest = tmp_path / "bare"
    host_git.init_bare(dest)
    spec = f"+HEAD:{BASE_REF}"
    for transport, url in ((None, source.as_uri()), ("https", source.as_uri()), ("file", "ext::x")):
        with pytest.raises(GitError, match="not allowed"):
            host_git.git("fetch", url, spec, git_dir=dest, transport=transport)  # type: ignore[arg-type]
    host_git.git("fetch", "-q", source.as_uri(), spec, git_dir=dest, transport="file")


def test_the_environment_of_git_is_only_ours(tmp_path: Path) -> None:
    made = host_git.git_env(tmp_path, None)
    assert made["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert made["GIT_CONFIG_NOSYSTEM"] == "1"
    assert made["GIT_TERMINAL_PROMPT"] == "0"
    assert made["GIT_ALLOW_PROTOCOL"] == ""
    assert not {k for k in made if "PROXY" in k.upper() or "TOKEN" in k or "ASKPASS" in k}


@pytest.mark.parametrize("text", ["git version 2.38.9", "git version 1.99", "gti", ""])
def test_an_old_git_is_refused(text: str) -> None:
    with pytest.raises(GitError, match=r"2\.39 or newer"):
        host_git.check_version(text)


@pytest.mark.parametrize("text", ["git version 2.39.0", "git version 2.43.0", "git version 3.0"])
def test_a_new_enough_git_is_accepted(text: str) -> None:
    host_git.check_version(text)
    host_git.check_version("git version 2.39.5 (Apple Git-154)")


def test_no_git_and_a_relative_git_dir_are_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="must be absolute"):
        host_git.git("status", git_dir=Path("mirror"))
    host_git._git.cache_clear()
    monkeypatch.setattr(host_git.shutil, "which", lambda name: None)
    with pytest.raises(GitError, match="not installed"):
        host_git.git("--version")
    host_git._git.cache_clear()


def test_a_git_that_hangs_is_given_up_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_git._git()
    monkeypatch.setattr(host_git, "_argv", lambda args, git_dir: ["/bin/sleep", "30"])
    with pytest.raises(GitError, match=r"timed out after 0\.2 s") as caught:
        host_git.git("fetch", timeout_s=0.2)
    assert caught.value.timed_out
    with (
        pytest.raises(GitError, match="timed out"),
        host_git.git_stream("ls-tree", git_dir=tmp_path, timeout_s=0.2) as out,
    ):
        out.read()


# ---------------------------------------------------------------- folders that are refused


def test_folders_that_are_not_a_whole_repository_exit_2(source: Path, tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    git(source, "worktree", "add", "-q", str(tmp_path / "worktree"), "-b", "w")
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").symlink_to(source / ".git")
    broken = tmp_path / "broken"
    (broken / ".git").mkdir(parents=True)
    for folder, message in (
        (tmp_path / "absent", "not a directory"),
        (source / "README.md", "not a directory"),
        (plain, "not the top folder"),
        (source / "src", "not the top folder"),
        (tmp_path / "worktree", "main checkout"),
        (linked, "main checkout"),
        (broken, "not a complete"),
    ):
        with pytest.raises(InputError, match=message):
            take(folder, tmp_path / "run")
        assert nothing_left(tmp_path / "run")


def test_oversized_or_countless_refs_are_refused(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intake_module, "_MAX_REF_FILES", 1)
    git(source, "branch", "second")
    with pytest.raises(InputError, match="more than 1 loose refs"):
        take(source, tmp_path / "run")
    monkeypatch.setattr(intake_module, "_MAX_REF_FILE_BYTES", 10)
    with pytest.raises(InputError, match="too large"):
        take(source, tmp_path / "run")


def test_a_path_with_a_line_break_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "a\nb")
    commit(repo, {"a": "x"})
    with pytest.raises(InputError, match="line break"):
        take(repo, tmp_path / "run")


@pytest.mark.parametrize("name", ["HEAD", "packed-refs", "config", "refs/heads/evil"])
def test_a_link_inside_dot_git_is_not_followed(source: Path, tmp_path: Path, name: str) -> None:
    secret = tmp_path / "secret"
    secret.write_text("ref: refs/heads/main\n")
    target = source / ".git" / name
    target.unlink(missing_ok=True)
    target.symlink_to(secret)
    with pytest.raises(InputError):
        take(source, tmp_path / "run")
    assert nothing_left(tmp_path / "run")


@pytest.mark.parametrize("name", ["refs", "refs/heads", "refs/tags/dir"])
def test_a_linked_folder_of_refs_is_refused(source: Path, tmp_path: Path, name: str) -> None:
    """Followed, `refs -> /` would copy the whole disk into the run's folder."""
    target = source / ".git" / name
    elsewhere = tmp_path / "elsewhere"
    if target.exists():
        target.rename(elsewhere)
    else:
        elsewhere.mkdir()
    target.symlink_to(elsewhere)
    with pytest.raises(InputError, match="is a link"):
        take(source, tmp_path / "run")
    assert nothing_left(tmp_path / "run")


def test_a_loose_ref_is_small(source: Path, tmp_path: Path) -> None:
    (source / ".git" / "refs" / "heads" / "huge").write_bytes(b"0" * 5000)
    with pytest.raises(InputError, match="too large"):
        take(source, tmp_path / "run")


def test_a_fifo_inside_dot_git_does_not_hang(source: Path, tmp_path: Path) -> None:
    os.mkfifo(source / ".git" / "refs" / "heads" / "pipe")
    with pytest.raises(InputError, match="not a regular file"):
        take(source, tmp_path / "run")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[extensions]\n\trefStorage = reftable\n", "reftable"),
        ("[extensions]\n\tobjectFormat = md5\n", "object format"),
        ("[broken\n", "cannot be read"),
    ],
)
def test_a_config_it_cannot_serve_exits_2(
    source: Path, tmp_path: Path, text: str, message: str
) -> None:
    with (source / ".git" / "config").open("a") as config:
        config.write(text)
    with pytest.raises(InputError, match=message):
        take(source, tmp_path / "run")


def test_a_config_include_is_not_followed(source: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("[extensions]\n\trefStorage = reftable\n")
    with (source / ".git" / "config").open("a") as config:
        config.write(f"[include]\n\tpath = {other}\n")
    assert take(source, tmp_path / "run").base_sha


def test_paths_with_odd_characters_work(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "a b%20#é")
    head = commit(repo, {"a": "x"})
    assert take(repo, tmp_path / "run %41 #é").base_sha == head


# ---------------------------------------------------------------- trees no workspace can hold


def test_a_path_into_git_or_out_of_the_tree_is_refused(tmp_path: Path) -> None:
    for i, name in enumerate((b"..", b".git", b".", b"\xff", b"a\\b")):
        repo = make_repo(tmp_path / f"source{i}")
        blob = object_id(repo, "blob", b"x")
        inner = object_id(repo, "tree", b"100644 x\0" + bytes.fromhex(blob))
        raw_commit(
            repo,
            [
                (
                    "40000",
                    b"a",
                    object_id(repo, "tree", b"40000 " + name + b"\0" + bytes.fromhex(inner)),
                )
            ],
        )
        with pytest.raises(UnreadableTreeError):
            take(repo, tmp_path / f"run{i}")
        assert nothing_left(tmp_path / f"run{i}")


def test_a_name_twice_in_a_tree_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    one, two = object_id(repo, "blob", b"1"), object_id(repo, "blob", b"2")
    raw_commit(repo, [("100644", b"a", one), ("100755", b"a", two)])
    with pytest.raises(UnreadableTreeError, match="twice"):
        take(repo, tmp_path / "run")


def test_an_old_group_writable_mode_is_a_regular_file(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    head = raw_commit(repo, [("100664", b"a", object_id(repo, "blob", b"1"))])
    result = take(repo, tmp_path / "run")
    assert result.mirror.tree_reader(head).snapshot().entries["a"].mode == "100644"


def test_a_tree_that_unfolds_into_billions_of_paths_is_refused_quickly(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    entry, mode = object_id(repo, "blob", b"x"), "100644"
    for _ in range(10):
        data = b"".join(f"{mode} {i}".encode() + b"\0" + bytes.fromhex(entry) for i in range(10))
        entry, mode = object_id(repo, "tree", data), "40000"
    commit_tree(repo, entry)
    began = time.monotonic()
    with pytest.raises(UnreadableTreeError, match="more than 200000 files"):
        take(repo, tmp_path / "run")
    assert time.monotonic() - began < 30
    assert nothing_left(tmp_path / "run")


def test_a_file_list_over_the_cap_is_refused(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mirror_module, "MAX_LISTING_BYTES", 100)
    with pytest.raises(UnreadableTreeError, match="file list"):
        take(source, tmp_path / "run")


# ---------------------------------------------------------------- size


def test_a_history_over_the_limit_is_refused_before_git_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a": os.urandom(1_200_000)})
    monkeypatch.setattr(host_git.spawn, "run", lambda *a, **k: pytest.fail("git was started"))
    with pytest.raises(RepoTooLargeError, match=r"1 MB limit \(intake.max_repo_mb\)") as caught:
        take(repo, tmp_path / "run", max_repo_mb=1)
    assert isinstance(caught.value, InputError)
    assert nothing_left(tmp_path / "run")


def test_untracked_files_do_not_count(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a": "x"})
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "big").write_bytes(os.urandom(1_200_000))
    assert take(repo, tmp_path / "run", max_repo_mb=1).base_sha


def test_a_small_pack_that_unfolds_past_the_limit_is_refused(tmp_path: Path) -> None:
    repo = make_repo(tmp_path / "source")
    commit(repo, {"zeros": b"0" * 1_200_000})
    with pytest.raises(RepoTooLargeError):
        take(repo, tmp_path / "run", max_repo_mb=1)
    assert nothing_left(tmp_path / "run")


def _borrowing(tmp_path: Path) -> Path:
    """3 MB of history and 1.5 MB of files, all of it borrowed: measuring its own objects
    first sees nothing."""
    big = make_repo(tmp_path / "big")
    commit(big, {"a": os.urandom(1_500_000)})
    commit(big, {"a": os.urandom(1_500_000)})
    git(tmp_path, "clone", "-q", "--shared", str(big), "borrower")
    return tmp_path / "borrower"


def test_the_size_is_checked_again_after_the_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _borrowing(tmp_path)
    monkeypatch.setattr(host_git.spawn, "STOP_POLL_S", 60.0)  # the watch does not come round
    with pytest.raises(RepoTooLargeError):
        take(repo, tmp_path / "run", max_repo_mb=2)
    assert nothing_left(tmp_path / "run")


def test_the_fetch_is_stopped_once_it_passes_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes = iter([0, 0, 0, 10**9, 10**9])
    monkeypatch.setattr(intake_module, "_dir_bytes", lambda path: next(sizes))
    seen: list[bool] = []

    def fetch(*args: str, should_stop: Any = None, **kw: Any) -> bytes:
        if args[0] != "fetch":
            return host_git.git(*args, **kw)
        while not should_stop():
            seen.append(False)
        raise GitError("git fetch was stopped", stopped=True)

    monkeypatch.setattr(intake_module, "git", fetch)
    repo = make_repo(tmp_path / "source")
    commit(repo, {"a": "x"})
    with pytest.raises(RepoTooLargeError):
        take(repo, tmp_path / "run")
    assert seen == [False, False]


# ---------------------------------------------------------------- failure and cancellation


def test_a_run_has_one_mirror(source: Path, tmp_path: Path) -> None:
    result = take(source, tmp_path / "run")
    with pytest.raises(IntakeError, match="already has a mirror"):
        take(source, tmp_path / "run")
    assert HostMirror.open(result.mirror.path, result.base_sha)


def test_a_cancelled_intake_stops_git_and_leaves_nothing(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child stands in for a git that waits on the network."""
    real = host_git.spawn.run
    started: list[float] = []

    def slow(argv: list[str], **kw: Any) -> Any:
        if "fetch" in argv:
            started.append(time.monotonic())
            argv = ["/bin/sleep", "60"]
        return real(argv, **kw)

    monkeypatch.setattr(host_git.spawn, "run", slow)

    async def scenario() -> None:
        task = asyncio.create_task(intake(str(source), tmp_path / "run"))
        while not started:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert nothing_left(tmp_path / "run")

    asyncio.run(scenario())
    assert time.monotonic() - started[0] < 10


# ---------------------------------------------------------------- GitHub


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/pallets/click",
        "https://github.com/pallets/click/",
        "https://github.com/pallets/click.git",
        "https://www.GitHub.com/pallets/click",
        "git@github.com:pallets/click.git",
    ],
)
def test_github_urls(text: str) -> None:
    assert parse_repo(text) == RepoRef(owner="pallets", name="click")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "http://github.com/pallets/click",
        "https://gitlab.com/pallets/click",
        "https://github.com.evil.example/pallets/click",
        "https://github.com/pallets",
        "https://github.com/pallets/click/tree/main",
        "https://github.com/pallets/click?x=1",
        "https://github.com/pallets/click\n",
        "https://github.com/pallets/..",
        "https://user:s3cret@github.com/pallets/click",
        "git@gitlab.com:pallets/click",
        "ssh://git@github.com/pallets/click",
        "file:///etc",
        "ext::sh -c x://",
        "github.com/pallets/click",
        "a\0b",
    ],
)
def test_other_urls_are_refused_without_repeating_them(text: str) -> None:
    with pytest.raises(InputError) as caught:
        parse_repo(text)
    assert "s3cret" not in str(caught.value)


def test_anything_else_is_a_path() -> None:
    assert parse_repo("../repo") == Path("../repo")
    assert parse_repo("/a/b@c:d") == Path("/a/b@c:d")


def api_doc(**changes: Any) -> dict[str, Any]:
    doc = {
        "full_name": "octo/demo",
        "default_branch": "trunk",
        "size": 120,
        "private": False,
        "license": {"spdx_id": "MIT"},
        "stargazers_count": 1,
    }
    return {**doc, **changes}


@pytest.fixture
def github(source: Path, monkeypatch: pytest.MonkeyPatch) -> list[RepoRef]:
    """GitHub's git server is played by `source`. Collects which repositories were cloned."""
    cloned: list[RepoRef] = []
    real = intake_module._build

    def build(work: Path, run_dir: Path, url: str, transport: str, *rest: Any) -> Any:
        assert transport == "https"
        cloned.append(RepoRef(owner=url.split("/")[-2], name=url.split("/")[-1][:-4]))
        assert url.startswith("https://github.com/")
        return real(work, run_dir, source.as_uri(), "file", *rest)

    monkeypatch.setattr(intake_module, "_build", build)
    return cloned


def test_a_github_repository_is_measured_then_cloned(
    github: list[RepoRef], source: Path, tmp_path: Path
) -> None:
    with respx.mock:
        route = respx.get(f"{API}/octo/demo").respond(json=api_doc())
        result = take("https://github.com/octo/demo", tmp_path / "run")
    assert "authorization" not in route.calls.last.request.headers
    assert github == [RepoRef(owner="octo", name="demo")]
    assert result.base_sha == git(source, "rev-parse", "HEAD")
    assert (result.repo, result.default_branch, result.warnings) == (github[0], "trunk", ())


@pytest.mark.parametrize(("size_kb", "refused"), [(500 * 1024, False), (500 * 1024 + 1, True)])
def test_a_github_repository_over_500_mb_is_not_cloned(
    github: list[RepoRef], tmp_path: Path, size_kb: int, refused: bool
) -> None:
    with respx.mock:
        respx.get(f"{API}/octo/demo").respond(json=api_doc(size=size_kb))
        if refused:
            with pytest.raises(RepoTooLargeError, match="octo/demo"):
                take("https://github.com/octo/demo", tmp_path / "run")
        else:
            take("https://github.com/octo/demo", tmp_path / "run")
    assert len(github) == (0 if refused else 1)


def test_a_renamed_repository_is_cloned_under_its_new_name(
    github: list[RepoRef], tmp_path: Path
) -> None:
    with respx.mock:
        respx.get(f"{API}/old/name").respond(
            301, headers={"location": "https://api.github.com/repositories/7"}
        )
        respx.get("https://api.github.com/repositories/7").respond(json=api_doc())
        result = take("https://github.com/old/name", tmp_path / "run")
    assert github == [RepoRef(owner="octo", name="demo")]
    assert result.repo == github[0]
    assert result.warnings == ("old/name is now called octo/demo",)


def test_a_missing_or_private_repository_exits_2(github: list[RepoRef], tmp_path: Path) -> None:
    with respx.mock:
        respx.get(f"{API}/octo/demo").respond(404)
        with pytest.raises(InputError, match="does not exist on GitHub or is private"):
            take("https://github.com/octo/demo", tmp_path / "run")
    assert github == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403),
        httpx.Response(500),
        httpx.Response(200, json=[]),
        httpx.Response(200, json=api_doc(size=None)),
        httpx.Response(200, json=api_doc(size=-1)),
        httpx.Response(200, json=api_doc(size="1")),
        httpx.Response(200, json=api_doc(full_name="x")),
        httpx.Response(200, json=api_doc(full_name="a/b/../c")),
        httpx.Response(200, json=api_doc(default_branch="")),
        httpx.Response(200, json={}),
    ],
)
def test_github_misbehaving_is_an_error_and_nothing_is_cloned(
    github: list[RepoRef], tmp_path: Path, response: httpx.Response
) -> None:
    with respx.mock:
        respx.get(f"{API}/octo/demo").mock(return_value=response)
        with pytest.raises(GitHubError):
            take("https://github.com/octo/demo", tmp_path / "run")
    assert github == []


@pytest.mark.network
def test_a_real_github_repository(tmp_path: Path) -> None:
    result = take("https://github.com/octocat/Hello-World", tmp_path / "run")
    assert result.repo == RepoRef(owner="octocat", name="Hello-World")
    assert result.default_branch == "master"
    assert result.mirror.tree_reader(result.base_sha).paths() == {"README"}
    first = "553c2077f0edc3d5dc5d17262f6aa498e69d6f8e"  # its first commit, by id
    assert (
        take("https://github.com/octocat/Hello-World", tmp_path / "r2", ref=first).base_sha == first
    )
    with pytest.raises(InputError):
        take("https://github.com/octocat/Hello-World", tmp_path / "r3", ref="no-such-branch")
