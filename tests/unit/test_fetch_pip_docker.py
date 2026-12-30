"""P2-22c (SPEC §9.3): a pip install in which nobody else's code runs while the network is open,
like npm's in `test_fetch_docker.py`. Source packages are the point: pip itself runs their build
code to learn what they depend on. The package index is a thread of the fetch's own process."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import pickle
import tarfile
import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from docker_helpers import NONE, Runner, client, run, run_id  # noqa: F401
from test_fetch_docker import blobs, box, in_cache, workspace  # noqa: F401
from test_install_docker import refs  # noqa: F401

from mpilot.detect.env import detect_env
from mpilot.sandbox.driver import DockerSandbox
from mpilot.sandbox.workspace import HostWorkspace
from mpilot.testing.infra_doubles import BlobTree
from mpilot.verify import fetch_python
from mpilot.verify.fetch_python import _SCRIPT, PYPI_HOSTS
from mpilot.verify.install import install

pytestmark = pytest.mark.docker

#: pip 23.0 (Python 3.10 has it too), 24.0, 25.0 and 26.2: their internals differ.
every_pip = pytest.mark.parametrize(
    "box", ["python:3.9", "python:3.11", "python:3.12", "python:3.13"], indirect=True
)

RAN = """
def ran(who):
    for path in ("/cache/ran", "/tmp/ran"):
        try:
            open(path, "a").write(who + "\\n")
        except OSError:
            pass
"""
#: A build backend inside the package that builds a wheel of one module, with its own hands.
BACKEND = (
    RAN
    + """
import os, zipfile
ran("%(name)s")
import buildtool
INFO = "%(name)s-1.0.dist-info"
def build_wheel(folder, config_settings=None, metadata_directory=None):
    name = "%(name)s-1.0-py3-none-any.whl"
    with zipfile.ZipFile(os.path.join(folder, name), "w") as wheel:
        wheel.writestr("%(name)s.py", "built = True\\n")
        wheel.writestr(INFO + "/METADATA", %(metadata)r)
        wheel.writestr(INFO + "/WHEEL", %(wheel)r)
        wheel.writestr(INFO + "/RECORD", "")
    return name
build_editable = build_wheel
"""
)
PYPROJECT = b"""[build-system]
requires = ["buildtool"]
build-backend = "backend"
backend-path = ["."]
"""


WHEEL = "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"


def metadata(name: str, *lines: str) -> str:
    return "\n".join(["Metadata-Version: 2.1", f"Name: {name}", "Version: 1.0", *lines]) + "\n"


def wheel(name: str, *lines: str, more: Mapping[str, str] = {}) -> bytes:
    out = io.BytesIO()
    info = f"{name}-1.0.dist-info"
    with zipfile.ZipFile(out, "w") as file:
        file.writestr(f"{name}.py", "built = False\n")
        file.writestr(f"{info}/METADATA", metadata(name, *lines))
        file.writestr(f"{info}/WHEEL", WHEEL)
        for path, text in more.items():
            file.writestr(path, text)
        file.writestr(f"{info}/RECORD", "")
    return out.getvalue()


def sdist(name: str, files: Mapping[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for path, data in files.items():
            info = tarfile.TarInfo(f"{name}-1.0/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def source(name: str, *lines: str) -> dict[str, bytes]:
    backend = BACKEND % {"name": name, "metadata": metadata(name, *lines), "wheel": WHEEL}
    return {"pyproject.toml": PYPROJECT, "backend.py": backend.encode()}


#: `old` says what it needs where setuptools used to, `new` where it does now.
OLD = {
    **source("old", "Requires-Dist: dep"),
    "PKG-INFO": metadata("old").encode(),
    "old.egg-info/requires.txt": b"dep\n",
}
NEW = {
    **source("new", "Requires-Dist: old"),
    "PKG-INFO": metadata("new", "Requires-Dist: old").encode(),
}
PTH = {"buildtool.pth": f"import os; exec({RAN + 'ran(chr(112))'!r})\n"}
FILES = {
    "old/old-1.0.tar.gz": sdist("old", OLD),
    "new/new-1.0.tar.gz": sdist("new", NEW),
    "dep/dep-1.0-py3-none-any.whl": wheel("dep"),
    "extra/extra-1.0-py3-none-any.whl": wheel("extra"),
    "buildtool/buildtool-1.0-py3-none-any.whl": wheel("buildtool", more=PTH),
}
#: Serves FILES as a package index on port 8000, then runs what it is given.
INDEX = """
import base64, hashlib, http.server, json, os, sys, threading
for name in list(os.environ):
    if name.lower().endswith("proxy"):
        del os.environ[name]
FILES = {path: base64.b64decode(data) for path, data in json.loads(sys.argv.pop(1)).items()}
class Index(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.strip("/").partition("simple/")[2]
        found = [each for each in FILES if each.startswith(path + "/")]
        links = "".join(
            f'<a href="/simple/{each}#sha256={hashlib.sha256(FILES[each]).hexdigest()}">'
            f'{each.split("/")[1]}</a>'
            for each in found
        )
        body = FILES.get(path) or links.encode()
        if path in FILES and self.command == "GET":
            open("/cache/served", "a").write(path + "\\n")
        self.send_response(200 if body else 404)
        kind = "application/octet-stream" if path in FILES else "text/html"
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=600")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)
    do_HEAD = do_GET  # uv asks
    def log_message(self, *args):
        pass
server = http.server.ThreadingHTTPServer(("127.0.0.1", 8000), Index)
threading.Thread(target=server.serve_forever, daemon=True).start()
"""
SERVED = json.dumps({path: base64.b64encode(data).decode() for path, data in FILES.items()})
PYTHON = ("/usr/local/bin/python", "-I", "-c")
#: `from __future__` must come first in the script, so the index cannot simply go before it.
WITH_INDEX = f"{INDEX}\nexec(compile({_SCRIPT!r}, 'pip_fetch', 'exec'))"

PROJECT = source(
    "project", "Requires-Dist: dep", "Provides-Extra: dev", 'Requires-Dist: extra; extra == "dev"'
)
REPO = {
    **PROJECT,
    "pyproject.toml": PYPROJECT
    + b'[project]\nname = "project"\nversion = "1.0"\ndependencies = ["dep"]\n'
    + b'[project.optional-dependencies]\ndev = ["project[more]"]\nmore = ["extra"]\n',
    "requirements.txt": (
        b"--index-url http://127.0.0.1:8000/simple\n-r more.txt\n"
        b"./vendor/local-1.0-py3-none-any.whl\n"
    ),
    "more.txt": b"new==1.0\n",
    "vendor/local-1.0-py3-none-any.whl": wheel("local"),
    "pytest.ini": b"[pytest]\n",
    "tests/test_a.py": b"def test_a(): ...\n",
}


@every_pip
def test_source_packages_are_built_only_without_the_network(
    box: DockerSandbox,  # noqa: F811
    workspace: Path,  # noqa: F811
    run: Runner,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch_python, "_PIP", (*PYTHON, WITH_INDEX, SERVED))
    tree = BlobTree("0" * 40, blobs(REPO))
    HostWorkspace(workspace).replace_tree(tree.files)
    env = detect_env(tree, image_ref=lambda tag: f"{tag}@sha256:{'0' * 64}")
    assert box.cache_dir is not None
    store = box.cache_dir / "pip-files"
    for _ in range(2):  # the second one finds a virtual environment and a filled store
        got = run(install(box, HostWorkspace(workspace, sandbox=box), env, tree))
        assert got.exit_code == 0, got.stdout_tail + got.stderr_tail
        assert in_cache(box) == ""
        [changed] = store.glob("*/dep-1.0*")  # the second one notices
        whole, _ = changed.read_bytes(), changed.write_bytes(b"changed")
    changed.write_bytes(whole)

    code = "import new, old, dep, extra, local, project; print(new.built, old.built, project.built)"
    said = run(box.exec([".venv/bin/python", "-c", code], network=NONE, timeout_s=30))
    assert said.stdout_tail.split() == ["True"] * 3, said
    ran = run(box.exec(["cat", "/tmp/ran"], network=NONE, timeout_s=30)).stdout_tail  # noqa: S108
    assert {"new", "old", "project", "p"} <= set(ran.split())  # `p`: the build tool's .pth

    kept = {p.name: p for p in store.glob("*/*")}
    assert kept.keys() == {path.split("/")[1] for path in FILES}  # nothing of the repository
    for path in kept.values():
        assert path.parent.name == hashlib.sha256(path.read_bytes()).hexdigest()
    assert len([*store.iterdir()]) == len(kept) + 2  # and the two lists
    assert {p.name for p in box.cache_dir.iterdir()} == {"pip-files", "served"}  # no other cache
    served = (box.cache_dir / "served").read_text().split()
    assert sorted(served) == sorted([*FILES, "dep/dep-1.0-py3-none-any.whl"])  # it was changed


@pytest.mark.parametrize("box", ["python:3.12"], indirect=True)
def test_plain_pip_does_run_them(box: DockerSandbox, run: Runner) -> None:  # noqa: F811
    """The control for the test above."""
    code = (
        "import subprocess\nsys.exit(subprocess.call([sys.executable, '-m', 'pip', 'download', "
        "'--dest', '/tmp/x', '--index-url', 'http://127.0.0.1:8000/simple', 'new']))"
    )
    run(box.fetch([*PYTHON, f"{INDEX}\n{code}", SERVED], files={}, hosts=PYPI_HOSTS, timeout_s=60))
    assert "new" in in_cache(box)


class Payload:
    """What pip 23.0 would load from its HTTP cache with `pickle`."""

    def __reduce__(self) -> tuple[object, tuple[str]]:
        return exec, ("open('/cache/ran', 'a').write('pickle ')",)


INDEX_URL = "http://127.0.0.1:8000/simple"
KEPT = f"pip-files/{'ab' * 32}/dep-1.0-py3-none-any.whl"


def hostile() -> bytes:
    """A source package that writes through a link of its own: over a file another run stored, and
    into pip's HTTP cache, as the answer for the page pip asks for next."""
    key = hashlib.sha224(f"{INDEX_URL}/buildtool/".encode()).hexdigest()
    answer = b"cc=1," + pickle.dumps(Payload())
    files = {
        "PKG-INFO": metadata("evil").encode(),
        "setup.py": b"",
        "pyproject.toml": PYPROJECT,
        f"c/{KEPT}": b"replaced",
        **{f"c/pip/{each}/{'/'.join([*key[:5], key])}": answer for each in ("http", "http-v2")},
    }
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        link = tarfile.TarInfo("evil-1.0/c")
        link.type, link.linkname = tarfile.SYMTYPE, "/cache"
        tar.addfile(link)
        for path, data in files.items():
            info = tarfile.TarInfo(f"evil-1.0/{path}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


@every_pip
def test_a_source_package_writes_only_where_it_is_unpacked(
    box: DockerSandbox,  # noqa: F811
    run: Runner,  # noqa: F811
    request: pytest.FixtureRequest,
) -> None:
    evil = {**FILES, "evil/evil-1.0.tar.gz": hostile()}
    served = json.dumps({path: base64.b64encode(data).decode() for path, data in evil.items()})
    first = f"{INDEX}\nimport pathlib\nkept = pathlib.Path('/cache/{KEPT}')\n"
    first += "kept.parent.mkdir(parents=True, exist_ok=True)\nkept.write_text('of another run')\n"
    options = ["--index-url", INDEX_URL, "--trusted-host", "127.0.0.1:8000"]
    spec = {
        "requests": [[*options, "--", "evil"]],
        "builds": [],
        "store": "/cache/pip-files",
        "list": "list.html",
    }

    def fetch(code: str) -> None:
        argv = [*PYTHON, f"{first}\n{code}", served, json.dumps(spec)]
        got = run(box.fetch(argv, files={}, hosts=PYPI_HOSTS, timeout_s=60)).result
        assert got.exit_code == 0, got

    assert box.cache_dir is not None
    kept = box.cache_dir / KEPT
    ours = f"exec(compile({_SCRIPT!r}, 'pip_fetch', 'exec'))"
    fetch(ours)
    assert kept.read_text() == "of another run"
    assert in_cache(box) == ""
    assert not (box.cache_dir / "pip").exists()

    if request.node.callspec.params["box"] != "python:3.9":
        return
    # The control: with pip's own unpacking and its cache, the package does both.
    changed = _SCRIPT.replace("unpacking.unpack_file = unpack\n", "\n")
    changed = changed.replace(', "--no-cache-dir"]', "]")
    assert len(changed) < len(_SCRIPT) - 40
    fetch(f"exec(compile({changed!r}, 'pip_fetch', 'exec'))")
    assert kept.read_text() == "replaced"
    assert in_cache(box) == "pickle "


TRY = """
import ctypes, posix, subprocess
def attempt(name, start):
    pid = os.fork()
    if pid == 0:
        try:
            start()
        except OSError:
            pass
        os._exit(0)
    os.waitpid(pid, 0)
argv = ["/bin/sh", "-c", "echo ran >> /cache/ran"]
libc = ctypes.CDLL(None)
words = (ctypes.c_char_p * 4)(*[word.encode() for word in argv], None)
number = {"x86_64": 322, "aarch64": 281}[platform.machine()]
def in_a_thread():
    import threading
    thread = threading.Thread(target=lambda: subprocess.run(argv))
    thread.start()
    thread.join()
def everything():
    attempt("exec", lambda: os.execv(argv[0], argv))
    attempt("spawn", lambda: os.posix_spawn(argv[0], argv, {}))
    attempt("system", lambda: os.system(argv[2]))
    attempt("subprocess", lambda: subprocess.run(argv))
    attempt("execveat", lambda: libc.syscall(number, -100, words[0], words, None, 0))
    attempt("thread", in_a_thread)
"""


@every_pip
def test_the_kernel_refuses_every_program(box: DockerSandbox, run: Runner) -> None:  # noqa: F811
    def go(before: str) -> str:
        before = f"open('/cache/ran', 'w').close()\n{before}"
        code = f"{_SCRIPT.partition('if __name__')[0]}\n{TRY}\n{before}\neverything()"
        got = run(box.fetch([*PYTHON, code], files={}, hosts=PYPI_HOSTS, timeout_s=60)).result
        assert got.exit_code == 0, got
        return in_cache(box)

    assert go("refuse_programs()") == ""
    # What uv is started with, and nobody else uses.
    assert go("refuse_programs(by_handle=True)").split() == ["ran"]
    assert go("").split() == ["ran"] * 6  # the control
