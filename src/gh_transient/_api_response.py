"""Recognize the initial response frame of a single gh api --include call."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from typing import NamedTuple

_CONFLICTING_OPTIONS = {"--include", "--paginate", "--slurp", "--verbose", "--help"}
_STATUS_LINE = re.compile(rb"HTTP/[0-9]+\.[0-9]+ ([1-5][0-9]{2})(?: [^\r\n]*)?\n")
_PROJECTION_OPTIONS = {"--jq", "--template", "--silent"}


class ResponseFrame(NamedTuple):
    status: int
    headers_offset: int
    body_offset: int


def include_status(args: Sequence[str]) -> list[str] | None:
    if not args or args[0] != "api":
        return None
    # Include and help are the API command's boolean short options. Reject
    # them even when they lead a shorthand bundle or carry a value.
    for argument in args[1:]:
        name = argument.partition("=")[0]
        if name in _CONFLICTING_OPTIONS or name.startswith(("-i", "-h")):
            return None
    return ["api", "--include", *args[1:]]


def response_frame(stdout: bytes) -> ResponseFrame | None:
    match = _STATUS_LINE.match(stdout)
    if match is None:
        return None
    # gh prints LF after the status and CRLF after each header and the
    # final blank line. The body may contain the same delimiter.
    end = stdout.find(b"\n\r\n", match.end() - 1)
    if end == -1:
        return None
    return ResponseFrame(int(match[1]), match.end(), end + len(b"\n\r\n"))


def response_headers(
    stdout: bytes, frame: ResponseFrame, names: Collection[bytes]
) -> dict[bytes, list[bytes]]:
    headers: dict[bytes, list[bytes]] = {}
    for line in stdout[frame.headers_offset : frame.body_offset].split(b"\r\n"):
        name, separator, value = line.partition(b":")
        name = name.lower()
        if separator and name in names:
            headers.setdefault(name, []).append(value.strip(b" \t"))
    return headers


def has_projection_option(args: Sequence[str]) -> bool:
    # Flag presence is enough to withhold body evidence. An attached value
    # can resemble a short-option cluster, and empty filters are not special.
    for argument in args[1:]:
        name = argument.partition("=")[0]
        if name in _PROJECTION_OPTIONS or (
            name.startswith("-")
            and not name.startswith("--")
            and any(flag in name for flag in "qt")
        ):
            return True
    return False
