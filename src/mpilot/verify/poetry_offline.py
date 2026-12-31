"""Poetry without a network (SPEC §9.3). Poetry has no such option: it asks the index about every
package it installs, even with a lockfile. So `poetry_fetch.py` keeps the answers it gets, and in
the offline install the command `poetry` is this file, which starts Poetry with those answers.

Like `pip_fetch.py` this runs in a container and is not imported by mpilot. The Python is that of
Poetry (3.9 to 3.13), the version of Poetry the one in the images, 2.2.1.
"""

from __future__ import annotations

from typing import Any

from mpilot.verify.index_answers import keep, kept, question


def keep_response(url: str, headers: Any, response: Any) -> None:
    keep(
        question(url, dict(headers or {}).get("Accept")),
        [response.content],
        status=response.status_code,
        url=response.url,
        type=response.headers.get("Content-Type"),
        encoding=response.encoding,
    )


def kept_response(url: str, headers: Any) -> Any:
    from requests import Response

    found = kept(question(url, dict(headers or {}).get("Accept")))
    if found is None:
        return None
    content, about = found
    response = Response()
    response.status_code = about["status"]
    response.url = about["url"]
    response.encoding = about["encoding"]
    if about["type"]:
        response.headers["Content-Type"] = about["type"]
    response._content = content.read_bytes()
    return response


def request(self: Any, method: str, url: str, raise_for_status: bool = True, **options: Any) -> Any:
    """Instead of `Authenticator.request`."""
    from poetry.exceptions import PoetryError

    plain = method.lower() == "get" and not options.get("stream")
    response = kept_response(url, options.get("headers")) if plain else None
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
