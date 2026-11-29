"""Validate the REST pagination cursor before it becomes another gh argument."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import SplitResult, parse_qsl, urlsplit, urlunsplit

_LINK = re.compile(r'<([^<>]+)>;[ \t]*rel="([a-z]+)"[ \t]*(?:,[ \t]*(?=\S)|$)')
_GH_PLACEHOLDER = re.compile(r":(?:owner|repo|branch)\b", re.ASCII)
_GRAPHQL_PATHS = {"/graphql", "/api/graphql"}


@dataclass(frozen=True, slots=True, repr=False)
class PageURL:
    url: str
    origin: tuple[str, int]
    target: tuple[str, str]


def _split(url: str) -> SplitResult | None:
    if (
        not url.startswith("https://")
        or any(not 33 <= ord(char) <= 126 for char in url)
        or any(char in url for char in "\\{}#")
        or _GH_PLACEHOLDER.search(url)
    ):
        return None
    try:
        parts = urlsplit(url)
        if (
            not parts.hostname
            or "%" in parts.netloc
            or parts.username is not None
            or parts.port == 0
            or not parts.path
            or parts.path.rstrip("/") in _GRAPHQL_PATHS
        ):
            return None
    except ValueError:
        return None
    return parts


def initial_page(url: str) -> PageURL | None:
    parts = _split(url)
    if parts is None:
        return None
    if not any(key == "per_page" and value for key, value in parse_qsl(parts.query)):
        separator = "&" if parts.query else ""
        parts = parts._replace(query=f"{parts.query}{separator}per_page=100")
    return _page_url(parts)


def _page_url(parts: SplitResult) -> PageURL:
    hostname = parts.hostname
    assert hostname is not None
    return PageURL(
        urlunsplit(parts), (hostname, parts.port or 443), (parts.path, parts.query)
    )


class InvalidPaginationLink(ValueError):
    pass


def next_page(link: bytes, origin: tuple[str, int]) -> PageURL | None:
    # GitHub uses absolute Link targets with first/prev/next/last relations.
    # Parse all entries before trusting absence of a next link as completion.
    header = link.decode("ascii", errors="replace").strip()
    if not header:
        raise InvalidPaginationLink
    index = 0
    following: PageURL | None = None
    while index < len(header):
        entry = _LINK.match(header, index)
        if entry is None:
            raise InvalidPaginationLink
        index = entry.end()
        if entry[2] != "next":
            continue
        target = _split(entry[1])
        if target is None or following is not None:
            raise InvalidPaginationLink
        following = _page_url(target)
        if following.origin != origin:
            raise InvalidPaginationLink
    return following
