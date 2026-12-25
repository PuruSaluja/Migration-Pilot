"""How often the test-file scan stops real repositories (P2-15n, SPEC §11.2).

    uv run python scripts/measure-false-stops.py [--all] [name ...]

Fetches each repository at its pinned commit into `~/.cache/mpilot-scan` (kept for the next run;
needs the network the first time, never runs repository code), runs `setup_files` on it and prints
how many findings would stop a baseline; names or `--all` print the findings too. The first 15 are
the repositories P2-15n was fixed on, the other 25 were first scanned after the fixes.
"""

# ruff: noqa: T201, S603 (a command-line report that runs git on pinned commits)
from __future__ import annotations

import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from mpilot.policy.test_scan import setup_files
from mpilot.testing.doubles import DictTree

CACHE = Path.home() / ".cache" / "mpilot-scan"
PINNED = (
    "axios/axios@c044b62edc4eca49a19928a12cd480d706054e9f",
    "expressjs/express@43fca52d28a422c8be48fd489cbd4f2d6152bab6",
    "mochajs/mocha@2276e75ae24b99718bf0ef639442d705f05cbbb2",
    "jestjs/jest@53902826d3c89a5921e21360499de4f6d3510416",
    "vitejs/vite@744c1c3c6a98234674b51a081467c4c17e16337f",
    "vitest-dev/vitest@6dcac14e55bd7143081a03f0d3fedf1c67d515e3",
    "typeorm/typeorm@a68efbacdfceca3f2b76ffcbdf7de7c1ab8b09a5",
    "date-fns/date-fns@a9739fb3e5384a810e90d7376446f6d84ecc5029",
    "reduxjs/redux@82edd722b27385c2a42713d4ce4b30c8cf512b5b",
    "react-hook-form/react-hook-form@39e152e350737a14fdbe436d57e648b692ac10f6",
    "TypeStrong/ts-node@ddb05ef23be92a90c3ecac5a0220435c65ebbd2a",
    "nrwl/nx@1678f268224ecefd75e137389f07c4616d14776b",
    "facebook/create-react-app@6254386531d263688ccfa542d0e628fbc0de0b28",
    "nestjs/nest@ae947f4d266fce1cc198a70fb145b73a69748d55",
    "apollographql/apollo-client@20ccba6ee6c26d27f8b55257bb3216690d3ce5d3",
    "TanStack/query@40991b1632e48d50b43c0016fdf4253bd78bc62e",
    "pmndrs/zustand@6fd8b3920fcfeab8d3b977db40e548ff66e5264b",
    "colinhacks/zod@43ef1883df72bf73116cd49c5f9e5be057a6ced1",
    "fastify/fastify@683453c4734ec0e15e11de66d1ce659a232a9776",
    "koajs/koa@87a110705c2e108d30cc87bb8e4468eb34904e45",
    "prettier/prettier@7daf52eaa21350924c6ad5a72c614cc887edd34e",
    "sindresorhus/got@4167819633e1f340d1279e35a9996676dcbbc35f",
    "chartjs/Chart.js@75ccd56ecb4f19b4ae28acec85cab66aa189c4d5",
    "markedjs/marked@59f801ed6b8ed7c7313cbc38832c07a5263768a1",
    "winstonjs/winston@ff0b79de8562bb322c390fbc82fe71c11f373428",
    "socketio/socket.io@14be6b2215da7c359cc3fd4cd7d5b8e0d1850f6f",
    "Automattic/mongoose@9f2da42c3cdda2562c5c6c86a754348a55064177",
    "sequelize/sequelize@fd02df6ba68df6ef002584bffe011ca50d9dd730",
    "formatjs/formatjs@3f87954ff7676cb21b5f45ec25f9e610f5f85bb6",
    "reduxjs/react-redux@9b118e65713b308298c2fe2b21712893fed1ec5c",
    "remix-run/react-router@be57755bccfb62233f3dbf456317a30ceadbe2b0",
    "testing-library/react-testing-library@20ce75f2907ca0e5c5a8ae595c0e9a4e368c7800",
    "storybookjs/storybook@6d462d75cebc8b5cd281d6315a50a397437de03e",
    "vuejs/core@b5448f0c6a6deac5307b09e012aeb035f277004f",
    "svgdotjs/svg.js@58743d9f56b904b2dea63959feb8eb6b9c3a21b9",
    "moment/luxon@f427515a38f6a671f8de663e6bcc040ed81f114e",
    "ajv-validator/ajv@7631d52e32ab0819186e2423c1acd4fd48cc84c0",
    "immerjs/immer@06364d1444eb72619418154391762dc589c65890",
    "jaredhanson/passport@217018dbc46dcd4118dd6f2c60c8d97010c587f8",
    "helmetjs/helmet@6a011e7678f6e9f373b0057c57d8f4be880a87a9",
)
REPOS = dict(pin.split("@") for pin in PINNED)


class RepoTree(DictTree):
    """A repository's files; `read_text` gives None for links and files that are not text."""

    def read_text(self, rel_path: str) -> str | None:
        return self.files.get(rel_path)


def git(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    command = ["git", "-C", str(repo), *args]
    return subprocess.run(command, input=stdin, capture_output=True, check=True).stdout


def load(slug: str, commit: str) -> RepoTree:
    repo = CACHE / slug.replace("/", "__")
    if not (repo / "FETCH_HEAD").exists():
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q", "--bare")
        git(repo, "fetch", "-q", "--depth", "1", f"https://github.com/{slug}.git", commit)
    blobs = []
    for record in git(repo, "ls-tree", "-rlz", commit).split(b"\0"):
        meta, _, path = record.partition(b"\t")
        if path and meta.split()[1] == b"blob":
            mode, _, sha, size = meta.split()
            blobs.append((path.decode(errors="replace"), mode, sha, int(size)))
    wanted = b"".join(sha + b"\n" for _, _, sha, _ in blobs)
    data = git(repo, "cat-file", "--batch", stdin=wanted)
    files: dict[str, str] = {}
    at = 0
    for path, mode, _, size in blobs:
        at = data.index(b"\n", at) + 1
        content = data[at : at + size]
        at += size + 1
        try:
            text = None if mode == b"120000" or b"\0" in content else content.decode()
        except UnicodeDecodeError:
            text = None
        files[path] = text  # type: ignore[assignment]
    return RepoTree(commit, files)


def measure(slug: str) -> tuple[str, int, int, float, list[str]]:
    tree = load(slug, REPOS[slug])
    start = time.monotonic()
    found = setup_files(tree)
    took = time.monotonic() - start
    stops = sorted({f"{w.kind.value}: {w.message}" for w in found.warnings if w.blocking})
    return slug, len(tree.files), len(found.files), took, stops


def main() -> None:
    show = {arg for arg in sys.argv[1:] if arg != "--all"}
    stopped = 0
    with ProcessPoolExecutor(6) as pool:
        for slug, files, setup, took, stops in pool.map(measure, REPOS):
            stopped += bool(stops)
            print(f"{slug:42} files={files:6} setup={setup:4} stops={len(stops):4} {took:.1f}s")
            if "--all" in sys.argv or slug in show or slug.split("/")[1] in show:
                print("".join(f"    {stop}\n" for stop in stops), end="")
    print(f"{stopped} of {len(REPOS)} stopped")


if __name__ == "__main__":
    main()
