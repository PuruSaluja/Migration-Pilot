"""GitHub REST (SPEC §11.6). So far only what intake needs before cloning: the unauthenticated
`repo_info` of D8, through the host-side fetch of §9.3. P4-20/P4-21 add the credentialed adapter.
"""

from __future__ import annotations

from typing import Any, Final

from mpilot.core.errors import InputError, MpilotError
from mpilot.knowledge.fetch import Fetcher, FetchError, NotFoundError
from mpilot.vcs.base import RepoInfo, RepoRef

API_HOST: Final = "api.github.com"
_MAX_BYTES: Final = 1 << 20
_TIMEOUT_S: Final = 30.0


class GitHubError(MpilotError):
    """GitHub did not answer, or not as its API does."""


async def fetch_repo_info(repo: RepoRef, fetcher: Fetcher | None = None) -> RepoInfo:
    """`GET /repos/{o}/{r}` without credentials. A missing or private repository (GitHub does
    not say which) is an `InputError` (exit 2). A renamed one answers under its new name, in
    `full_name`."""
    fetcher = fetcher or Fetcher(frozenset({API_HOST}), max_bytes=_MAX_BYTES, timeout_s=_TIMEOUT_S)
    try:
        doc = await fetcher.get_json(f"https://{API_HOST}/repos/{repo.slug}")
    except NotFoundError:
        raise InputError(
            f"{repo.slug} does not exist on GitHub or is private; clone a private repository "
            "yourself and give its local path"
        ) from None
    except FetchError as exc:
        raise GitHubError(
            f"cannot look up {repo.slug}: {exc} (403 or 429 means GitHub's hourly limit for "
            "anonymous requests; try later or give a local path)"
        ) from exc
    try:
        return _repo_info(doc)
    except (KeyError, TypeError, ValueError) as exc:
        raise GitHubError(f"GitHub's answer for {repo.slug} has an unexpected shape") from exc


def _repo_info(doc: Any) -> RepoInfo:
    owner, _, name = str(doc["full_name"]).partition("/")
    license_ = doc.get("license")
    spdx = license_.get("spdx_id") if isinstance(license_, dict) else None
    return RepoInfo.model_validate(
        {
            "full_name": RepoRef(owner=owner, name=name).slug,
            "default_branch": doc["default_branch"],
            "size_kb": doc["size"],
            "license_spdx": None if spdx == "NOASSERTION" else spdx,
            "private": doc["private"],
        },
        strict=True,
    )
