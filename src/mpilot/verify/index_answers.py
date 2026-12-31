"""What a package index answered in a fetch, for an install without a network (SPEC §9.3). Poetry
and PDM have no offline mode: `poetry_fetch.py` and `pdm_fetch.py` keep the answers here, and
`poetry_offline.py` and `pdm_offline.py` give them again.

Like `pip_fetch.py` this runs in a container and is not imported by mpilot (Python 3.9 on).
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import tempfile
from collections.abc import Iterable
from typing import Any

#: The answers of this fetch, by what was asked.
known: dict[str, dict[str, Any]] = {}


def folder() -> pathlib.Path:
    return pathlib.Path(os.environ["MPILOT_CACHE"], "mpilot-answers")


def index() -> pathlib.Path:
    """What one fetch was told, a line of JSON for each answer: several runs share the cache."""
    return folder() / f"fetch-{os.environ['MPILOT_ANSWERS']}"


def question(url: str, accept: str | None) -> str:
    return json.dumps([url, accept])


def intact(name: str) -> pathlib.Path | None:
    """The file with this content, if there is one and it is what it was."""
    file = folder() / name
    if not file.is_file():
        return None
    digest = hashlib.sha256()
    with file.open("rb") as content:
        for block in iter(lambda: content.read(1 << 20), b""):
            digest.update(block)
    return file if digest.hexdigest() == name else None


def keep(asked: str, content: Iterable[bytes], **about: Any) -> pathlib.Path:
    """The content goes to a file named after its hash, which other fetches can use too. It comes
    in pieces: a package can be larger than the memory."""
    folder().mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    descriptor, new = tempfile.mkstemp(dir=folder())
    try:
        with open(descriptor, "wb") as file:
            for block in content:
                digest.update(block)
                file.write(block)
        name = digest.hexdigest()
        os.replace(new, folder() / name)  # whatever was there
    except BaseException:
        os.unlink(new)
        raise
    with index().open("ab") as lines:
        lines.write(json.dumps({**about, "asked": asked, "sha256": name}).encode() + b"\n")
    return folder() / name


def kept(asked: str) -> tuple[pathlib.Path, dict[str, Any]] | None:
    """None if there was no such answer, or if its file is not what it was."""
    if not known and index().is_file():
        lines = [json.loads(line) for line in index().read_bytes().splitlines()]
        known.update({about["asked"]: about for about in lines})  # at once: there are threads
    about = known.get(asked)
    content = intact(about["sha256"]) if about else None
    return None if about is None or content is None else (content, about)
