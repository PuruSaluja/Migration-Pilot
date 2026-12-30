"""Poetry without a network (SPEC §9.3). Poetry has no such option: it asks the index about every
package it installs, even with a lockfile. So `poetry_fetch.py` keeps the answers it gets, and in
the offline install the command `poetry` is this file, which starts Poetry with those answers.

Like `pip_fetch.py` this runs in a container and is not imported by mpilot. The Python is that of
Poetry (3.9 to 3.13), the version of Poetry the one in the images, 2.2.1.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import tempfile
from typing import Any

#: The answers that `kept` has read, by what was asked.
known: dict[str, dict[str, Any]] = {}


def folder() -> pathlib.Path:
    return pathlib.Path(os.environ["POETRY_CACHE_DIR"], "mpilot-answers")


def index() -> pathlib.Path:
    """What one fetch was told, a line of JSON for each answer: several runs share the cache."""
    return folder() / f"fetch-{os.environ['MPILOT_ANSWERS']}"


def question(url: str, headers: Any) -> str:
    return json.dumps([url, dict(headers or {}).get("Accept")])


def read(name: str) -> bytes | None:
    """The content, if there is a file with it."""
    file = folder() / name
    content = file.read_bytes() if file.is_file() else b""
    return content if hashlib.sha256(content).hexdigest() == name else None


def keep(asked: str, response: Any) -> None:
    """The content goes to a file named after its hash, which other fetches can use too."""
    content = response.content
    name = hashlib.sha256(content).hexdigest()
    about = {
        "asked": asked,
        "sha256": name,
        "status": response.status_code,
        "url": response.url,
        "type": response.headers.get("Content-Type"),
        "encoding": response.encoding,
    }
    folder().mkdir(parents=True, exist_ok=True)
    if read(name) is None:
        descriptor, new = tempfile.mkstemp(dir=folder())
        with open(descriptor, "wb") as file:
            file.write(content)
        os.replace(new, folder() / name)
    with index().open("ab") as lines:
        lines.write(json.dumps(about).encode() + b"\n")


def kept(asked: str) -> Any:
    """None if there was no such answer, or if its file is not what it was."""
    from requests import Response

    if not known and index().is_file():
        lines = [json.loads(line) for line in index().read_bytes().splitlines()]
        known.update({about["asked"]: about for about in lines})  # at once: Poetry has threads
    if asked not in known:
        return None
    about = known[asked]
    content = read(about["sha256"])
    if content is None:
        return None
    response = Response()
    response.status_code = about["status"]
    response.url = about["url"]
    response.encoding = about["encoding"]
    if about["type"]:
        response.headers["Content-Type"] = about["type"]
    response._content = content
    return response


def request(self: Any, method: str, url: str, raise_for_status: bool = True, **options: Any) -> Any:
    """Instead of `Authenticator.request`."""
    from poetry.exceptions import PoetryError

    plain = method.lower() == "get" and not options.get("stream")
    response = kept(question(url, options.get("headers"))) if plain else None
    if response is None:
        raise PoetryError(f"[mpilot] not fetched, and there is no network: {url}")
    if raise_for_status:
        response.raise_for_status()
    return response


def main() -> int:
    from poetry.console.application import main as poetry
    from poetry.utils.authenticator import Authenticator

    Authenticator.request = request
    return int(poetry())


if __name__ == "__main__":
    sys.exit(main())
