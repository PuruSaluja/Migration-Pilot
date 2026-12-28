"""The host-side knowledge fetch (SPEC §9.3, A8): how the orchestrator reads public metadata.

It runs on the host, so it is held narrow: https only, to exact allowlisted hosts on the
default port; redirects are followed only to such hosts; no credentials, cookies, netrc or
proxy settings from the environment go along; the unpacked body and the whole request are
capped. P3-01 reads the two registries through it, P5 the changelog sources.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

#: A registry's full document for a large package is tens of MB (`next`: 32 MB in 2026).
MAX_BYTES: Final = 100 * 1024 * 1024
TIMEOUT_S: Final = 120.0
MAX_REDIRECTS: Final = 5
#: Generic on purpose: nothing about the user or the machine is sent.
USER_AGENT: Final = "mpilot"


class FetchError(Exception):
    """The URL was not allowed, or did not give an answer within the rules."""


class NotFoundError(FetchError):
    """The host answered 404."""


class Fetcher:
    def __init__(
        self,
        allowed_hosts: frozenset[str],
        *,
        max_bytes: int = MAX_BYTES,
        timeout_s: float = TIMEOUT_S,
    ) -> None:
        self._allowed = allowed_hosts
        self._max_bytes = max_bytes
        self._timeout_s = timeout_s

    def _check(self, url: str) -> None:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise FetchError(f"not allowed: {url!r} is not a URL") from None
        if (
            parts.scheme != "https"
            or parts.hostname not in self._allowed
            or port not in (None, 443)
            or parts.username is not None
            or parts.password is not None
        ):
            raise FetchError(f"not allowed: {parts.scheme}://{parts.hostname} (§9.3 allowlist)")

    async def get(self, url: str) -> bytes:
        """The body of a 200 answer. `NotFoundError` for a 404, `FetchError` for the rest."""
        self._check(url)
        try:
            async with asyncio.timeout(self._timeout_s):
                return await self._follow(url)
        except TimeoutError:
            raise FetchError(f"timed out after {self._timeout_s:g} s: {url}") from None
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            raise FetchError(f"{type(exc).__name__}: {exc} ({url})") from exc

    async def get_json(self, url: str) -> Any:
        body = await self.get(url)
        try:
            return await asyncio.to_thread(json.loads, body)
        except (ValueError, RecursionError) as exc:
            raise FetchError(f"not a JSON document: {url} ({type(exc).__name__})") from exc

    async def _follow(self, url: str) -> bytes:
        # A client per request: no cookie outlives it. `trust_env=False`: no netrc, no proxy.
        async with httpx.AsyncClient(
            trust_env=False,
            follow_redirects=False,
            timeout=self._timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", url) as response:
                    target = response.headers.get("location")
                    if response.is_redirect and target:
                        url = str(response.url.join(target))
                        self._check(url)
                        client.cookies.clear()
                        continue
                    if response.status_code == 404:
                        raise NotFoundError(f"404: {url}")
                    if response.status_code != 200:
                        raise FetchError(f"{response.status_code}: {url}")
                    return await self._read(response)
        raise FetchError(f"more than {MAX_REDIRECTS} redirects: {url}")

    async def _read(self, response: httpx.Response) -> bytes:
        body = bytearray()
        async for chunk in response.aiter_bytes():  # unpacked: a gzip bomb is cut off here
            body += chunk
            if len(body) > self._max_bytes:
                raise FetchError(f"larger than {self._max_bytes} bytes: {response.url}")
        return bytes(body)
