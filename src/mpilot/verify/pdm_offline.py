"""PDM without a network (SPEC §9.3). PDM asks the index about every package it installs, even with
a lockfile, and all it asks goes through one place. So `pdm_fetch.py` keeps the answers, files of
packages included, and in the offline install the command `pdm` starts PDM with those answers.

Like `pip_fetch.py` this runs in a container and is not imported by mpilot. The Python is that of
PDM (3.9 to 3.13), the version of PDM the one in the images, 2.26.9.
"""

from __future__ import annotations

import os
import pathlib
import sys
from collections.abc import Iterator
from typing import Any

from mpilot.verify.index_answers import keep, kept, question

HEADERS = ("content-type", "content-encoding", "location")


def transport(inner: Any = None) -> Any:
    """What PDM asks through: `inner`, whose answers are kept, or without it the kept answers."""
    import httpx

    class File(httpx.SyncByteStream):
        def __init__(self, path: pathlib.Path) -> None:
            self.path = path

        def __iter__(self) -> Iterator[bytes]:
            with self.path.open("rb") as file:
                yield from iter(lambda: file.read(1 << 16), b"")

    class Transport(httpx.BaseTransport):
        def handle_request(self, request: Any) -> Any:
            url = str(request.url)
            asked = question(url, request.headers.get("Accept"))
            plain = request.method == "GET" and "Range" not in request.headers
            if inner is not None:
                response = inner.handle_request(request)
                if not plain or response.status_code >= 500:
                    return response
                headers = [each for each in response.headers.items() if each[0].lower() in HEADERS]
                try:  # as it was sent, perhaps compressed
                    file = keep(
                        asked, response.stream, status=response.status_code, headers=headers
                    )
                finally:
                    response.close()
                return httpx.Response(
                    response.status_code,
                    headers=response.headers,
                    stream=File(file),
                    extensions=response.extensions,
                )
            found = kept(asked) if plain else None
            if found is None:
                message = f"[mpilot] not fetched, and there is no network: {url}"
                raise httpx.UnsupportedProtocol(message, request=request)
            file, about = found
            return httpx.Response(about["status"], headers=about["headers"], stream=File(file))

        def close(self) -> None:
            if inner is not None:
                inner.close()

    return Transport()


def ask_through(change: Any) -> None:
    """From here on every client of PDM asks through what `change` makes of its transports: those
    of the sources, of a proxy, and the one for all else. Files on the disk are no question."""
    from pdm.models.session import PDMPyPIClient

    start = PDMPyPIClient.__init__

    def started(self: Any, *args: Any, **options: Any) -> None:
        start(self, *args, **options)
        self._transport = change(self._transport)
        self._mounts = {
            pattern: each if each is None or pattern.scheme == "file" else change(each)
            for pattern, each in self._mounts.items()
        }

    PDMPyPIClient.__init__ = started


def use_python(path: str) -> None:
    """To make a lockfile and nothing else. PDM itself would make a virtual environment or, for a
    Python that is in none, a `__pypackages__` folder, which the next command then uses. The
    options are those of the fetch, which has added what the project's settings say."""
    from pdm.core import Core
    from pdm.environments import PythonEnvironment
    from pdm.models.python import PythonInfo
    from pdm.project import Project

    Project.resolve_interpreter = lambda _: PythonInfo.from_path(path)
    Project.get_environment = lambda self: PythonEnvironment(self)
    Core._inject_cli_args = lambda *_: False


def main() -> None:
    from pdm.core import main as pdm
    from pdm.installers.manager import InstallManager

    # In front of PDM's cache, which would put every package into memory (`/tmp`) once more.
    ask_through(lambda _: transport())
    start = InstallManager.__init__

    def started(self: Any, *args: Any, **options: Any) -> None:
        start(self, *args, **options)
        self.use_install_cache = False  # links to the cache, which is thrown away

    InstallManager.__init__ = started
    if python := os.environ.get("MPILOT_PYTHON"):
        use_python(python)
    pdm(sys.argv[1:])
