"""The fetch of pip (SPEC §9.3). This file is not imported by mpilot: `fetch_python.py` sends its
text to the fetch container, where the image's Python (3.9 to 3.13) runs it with the image's pip.
So: the standard library and pip only, and nothing newer than Python 3.9. (`uv_fetch.py` uses
`refuse_programs` and `published` too.)

`pip download` runs the build code of every source package, to learn what it depends on. Here

- the kernel refuses to start any other program (`refuse_programs`), which is how pip runs build
  code, git and setup.py;
- of a source package only the files with its metadata are unpacked, and no links (`unpack`): older
  pips write through a link of the package to anywhere, for example into their HTTP cache, which
  they load with `pickle`. That cache is not used either;
- what a source package depends on is read from the metadata it was published with;
- what its build needs is downloaded too, for the install, which builds it without a network.

Every file is kept under its SHA-256, which is checked whenever the file is used again, and the
install gets a list of the files of its own fetch with their hashes (`--find-links`).
"""

from __future__ import annotations

import ctypes
import email.parser
import errno
import hashlib
import html
import importlib
import importlib.metadata
import io
import json
import os
import pathlib
import platform
import re
import shutil
import struct
import sys
import tarfile
import tempfile
import urllib.parse
import zipfile
from collections.abc import Callable
from functools import partial
from typing import IO, Any

#: (AUDIT_ARCH_*, the number of `execve`, the number of `execveat`)
SYSCALLS = {"x86_64": (0xC000003E, 59, 322), "aarch64": (0xC00000B7, 221, 281)}
#: From here on they are the x32 calls of x86_64: the same calls once more, `execve` too.
X32 = 0x40000000
MAX_BUILDS = 500
#: What is read of a source package: where setuptools and the others put its metadata.
METADATA = re.compile(
    r"PKG-INFO|pyproject\.toml|setup\.py|(?:[^/]+/)?[^/]+\.egg-info/(?:PKG-INFO|requires\.txt)"
)
#: What these backends ask for only when they are run.
ASKED_FOR_LATER = {
    "setuptools": ["wheel"],
    "hatchling": ["editables"],
    "pdm": ["editables"],
}

files: dict[str, str] = {}  # file name -> URL, for the list
#: What the builds need, each to be resolved by itself: (options, requirements).
builds: dict[tuple[tuple[str, ...], tuple[str, ...]], None] = {}
finders: list[Any] = []  # pip's `PackageFinder` of the request, last


def refuse_programs(*, by_handle: bool = False) -> None:
    """From here on neither this process nor a child can start a program (seccomp). `by_handle`
    leaves `execveat`, which only `os.execve` of an open file uses, for a program of ours."""
    arch, execve, execveat = SYSCALLS[platform.machine()]
    refuse = 0x00050000 | errno.EACCES  # SECCOMP_RET_ERRNO
    calls = [execve] if by_handle else [execve, execveat]
    rules = [
        (0x20, 0, 0, 4),  # load the architecture
        (0x15, 1, 0, arch),
        (0x06, 0, 0, 0x80000000),  # another one: SECCOMP_RET_KILL_PROCESS
        (0x20, 0, 0, 0),  # load the number of the system call
        (0x35, len(calls) + 1, 0, X32),  # this number or a higher one
        *((0x15, len(calls) - n, 0, call) for n, call in enumerate(calls)),
        (0x06, 0, 0, 0x7FFF0000),  # SECCOMP_RET_ALLOW
        (0x06, 0, 0, refuse),
    ]
    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *rule) for rule in rules))
    program = struct.pack("HxxxxxxP", len(rules), ctypes.addressof(code))
    libc = ctypes.CDLL(None, use_errno=True)
    no_new_privs, set_seccomp, with_filter = 38, 22, 2
    if (
        libc.prctl(no_new_privs, 1, 0, 0, 0) != 0
        or libc.prctl(set_seccomp, with_filter, program, 0, 0) != 0
    ):
        sys.exit(f"[mpilot] programs cannot be refused: {os.strerror(ctypes.get_errno())}")
    try:
        os.execv("/bin/false", ["false"])  # noqa: S606  (or this process ends, with a failure)
    except PermissionError:
        return


def unpack(filename: str, location: str, _content_type: Any = None) -> None:
    """Instead of pip's `unpack_file`: only METADATA, as new files with what the archive has."""
    into = pathlib.Path(location)

    def take(name: str, leading: str, read: Callable[[], IO[bytes] | None]) -> None:
        name = name[len(leading) :]
        if not METADATA.fullmatch(name) or {".", ".."} & {*name.split("/")}:
            return
        # pip looks whether there is a setup.py, and nobody reads it.
        content = None if name == "setup.py" else read()
        if content is not None or name == "setup.py":
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            with open(into / name, "wb") as file:
                shutil.copyfileobj(content or io.BytesIO(), file)

    into.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(filename):
        with zipfile.ZipFile(filename) as packed:
            leading = leading_folder(packed.namelist())
            for info in packed.infolist():
                if not info.is_dir():
                    take(info.filename, leading, partial(packed.open, info))
    else:
        with tarfile.open(filename, "r:*", encoding="utf-8") as tar:
            leading = leading_folder(tar.getnames())
            for member in tar.getmembers():
                if not member.isdir():
                    # A hard link is to another file of the archive; a symbolic one is not read.
                    file = member.isreg() or member.islnk()
                    read = partial(tar.extractfile, member) if file else lambda: None
                    take(member.name, leading, read)


def leading_folder(names: list[str]) -> str:
    """The folder everything in an archive is in, with its slash, or ""."""
    folders = {name.partition("/")[0] for name in names}
    return f"{folders.pop()}/" if len(folders) == 1 else ""


class Published(importlib.metadata.PathDistribution):
    def __init__(self, folder: pathlib.Path) -> None:
        super().__init__(folder)
        self.folder = folder

    def read_text(self, filename: str | os.PathLike[str]) -> str | None:
        """Python's own fails if the text is not UTF-8."""
        file = self.folder / filename
        return file.read_text("utf-8", "replace") if file.is_file() else None


def published(source: pathlib.Path) -> tuple[Any, list[str], list[str]]:
    """The metadata a source package was published with: PKG-INFO, requirements and extras."""
    info = source / "PKG-INFO"
    text = info.read_text("utf-8", "replace") if info.is_file() else ""
    headers = email.parser.HeaderParser().parsestr(text)
    requires = headers.get_all("Requires-Dist") or []
    extras = headers.get_all("Provides-Extra") or []
    if not requires:  # setuptools wrote them to another file for a long time
        folders = sorted([*source.glob("*.egg-info"), *source.glob("*/*.egg-info")])
        for folder in folders[:1]:
            requires = Published(folder).requires or []
            extras += re.findall(r'extra == "([^"]+)"', "\n".join(requires))
    return headers, [" ".join(each.split()) for each in requires], [*dict.fromkeys(extras)]


def published_metadata(source: pathlib.Path, name: str, version: str) -> pathlib.Path:
    """A `.dist-info` folder for a source package, from the metadata it was published with. (A
    folder of the repository has a PKG-INFO that mpilot wrote.)"""
    headers, requires, extras = published(source)
    name, version = headers.get("Name") or name, headers.get("Version") or version
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
        *(f"Requires-Python: {each}" for each in headers.get_all("Requires-Python") or []),
        *(f"Provides-Extra: {each}" for each in extras),
        *(f"Requires-Dist: {each}" for each in requires),
    ]
    # pip reads the name from the folder too.
    stem = "-".join(re.sub(r"[^\w.!+]+", "_", each) for each in (name, version))
    folder = pathlib.Path(tempfile.mkdtemp()) / f"{stem}.dist-info"
    folder.mkdir()
    text = "\n".join(" ".join(line.split()) for line in lines) + "\n"
    (folder / "METADATA").write_text(text, "utf-8")
    return folder


def index_options(finder: Any) -> tuple[str, ...]:
    """Where a build may get its packages from: as pip passes it on to its build environments,
    with what the requirements files say (`--no-index`, `--find-links vendor`)."""
    options = []
    for control in ("no_binary", "only_binary"):
        formats = ",".join(sorted(getattr(finder.format_control, control))) or ":none:"
        options.append(f"--{control.replace('_', '-')}={formats}")
    if getattr(finder, "allow_all_prereleases", False):
        options.append("--pre")
    releases = getattr(finder, "release_control", None)  # since pip 26
    if releases is not None:
        for name, value in releases.get_ordered_args():
            options.append(f"--{name.replace('_', '-')}={value}")
    urls = finder.index_urls
    options += [f"--index-url={urls[0]}"] if urls else ["--no-index"]
    options += [f"--extra-index-url={url}" for url in urls[1:]]
    options += [f"--find-links={link}" for link in finder.find_links]
    options += [f"--trusted-host={host}" for host in finder.trusted_hosts]
    options += ["--prefer-binary"] if finder.prefer_binary else []
    return tuple(options)


def prepare(self: Any, *_args: Any, **_kwargs: Any) -> None:
    """Instead of `SourceDistribution.prepare_distribution_metadata`, which runs the build."""
    req = self.req
    req.load_pyproject_toml()
    needs = [str(each) for each in req.pyproject_requires or ["setuptools", "wheel"]]
    options = index_options(finders[-1])
    builds[(options, tuple(needs))] = None
    for need in needs:
        for backend, later in ASKED_FOR_LATER.items():
            if re.match(rf"{backend}\b", need.strip(), re.IGNORECASE):
                builds[(options, tuple(later))] = None

    source = pathlib.Path(req.unpacked_source_directory)
    stem = re.sub(r"\.(tar\.\w+|tgz|zip)$", "", req.link.filename)
    name, _, version = stem.rpartition("-")
    folder = published_metadata(source, req.name or name or stem, version or "0")
    req.metadata_directory = str(folder)
    if req.req is None:
        req._set_requirement()
    else:
        req.warn_on_mismatching_name()
    req.assert_source_matches_version()


def sha256(path: str | pathlib.Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def place(store: str | pathlib.Path, digest: str, name: str) -> pathlib.Path:
    """Where a file is kept. pip takes the name from the URL, where `/` can be `%2F`."""
    if not re.fullmatch("[0-9a-f]{64}", digest) or "/" in name or name in ("", ".", ".."):
        raise ValueError(f"not the name of a package: {name!r}")
    return pathlib.Path(store) / digest / name


def stored(link: Any, download_dir: str, hashes: Any, *_args: Any, **_kwargs: Any) -> str | None:
    """Instead of pip's `_check_download_dir`: the file of an earlier fetch, if the index gives the
    SHA-256 of what is behind `link` and the file has it."""
    if link.scheme not in ("http", "https") or link.hash_name != "sha256":
        return None
    path = place(download_dir, link.hash.lower(), link.filename)
    if not path.is_file() or sha256(path) != path.parent.name:
        return None
    if hashes:
        hashes.check_against_path(str(path))
    return str(path)


def keep(self: Any, req: Any) -> None:
    """Instead of `RequirementPreparer.save_linked_requirement`, which copies to `--dest`. What
    is in the repository stays out: the install finds it there."""
    if req.link.scheme not in ("http", "https") or req.local_file_path is None:
        return
    part = tempfile.mkstemp(dir=self.download_dir)[1]
    shutil.copyfile(req.local_file_path, part)
    digest = sha256(part)
    kept = place(self.download_dir, digest, req.link.filename)
    kept.parent.mkdir(parents=True, exist_ok=True)
    os.replace(part, kept)  # whatever was there
    files[req.link.filename] = f"file://{urllib.parse.quote(str(kept))}#sha256={digest}"


def main(spec: dict[str, Any]) -> int:
    """`spec`: `requests`, the arguments of each `pip install`; `builds`, further requirements of
    builds; `store`, the folder for the files; `list`, the name of the list in it."""
    refuse_programs()
    # First, because the other modules import the function from this one.
    unpacking: Any = importlib.import_module("pip._internal.utils.unpacking")
    unpacking.unpack_file = unpack
    sdist: Any = importlib.import_module("pip._internal.distributions.sdist")
    sdist.SourceDistribution.prepare_distribution_metadata = prepare
    operations: Any = importlib.import_module("pip._internal.operations.prepare")
    operations.RequirementPreparer.save_linked_requirement = keep
    operations._check_download_dir = stored
    start = operations.RequirementPreparer.__init__

    def started(self: Any, *args: Any, **kwargs: Any) -> None:
        start(self, *args, **kwargs)
        finders.append(self.finder)

    operations.RequirementPreparer.__init__ = started
    pip = importlib.import_module("pip._internal.cli.main").main

    store = pathlib.Path(spec["store"])
    store.mkdir(parents=True, exist_ok=True)
    download = ["download", "--dest", str(store), "--no-input", "--disable-pip-version-check"]
    download += ["--progress-bar", "off", "--no-cache-dir"]
    for request in spec["requests"]:
        code = pip([*download, *request])
        if code:
            return int(code)
    options = index_options(finders[-1])
    builds.update(((options, tuple(each)), None) for each in spec["builds"])
    done: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
    while todo := [each for each in builds if each not in done]:
        if len(done) >= MAX_BUILDS:
            print("[mpilot] the source packages need too many different builds", file=sys.stderr)  # noqa: T201
            return 1
        done.add(todo[0])
        options, needs = todo[0]
        if needs:
            code = pip([*download, *options, "--", *needs])
            if code:
                what = " ".join(needs)
                print(f"[mpilot] needed to build a source package: {what}", file=sys.stderr)  # noqa: T201
                return int(code)

    links = "".join(
        f'<a href="{html.escape(url)}">{html.escape(name)}</a><br>\n'
        for name, url in sorted(files.items())
    )
    part = tempfile.mkstemp(dir=store)[1]
    pathlib.Path(part).write_text(f"<!DOCTYPE html>\n<html><body>\n{links}</body></html>\n")
    os.replace(part, store / spec["list"])
    return 0


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))
