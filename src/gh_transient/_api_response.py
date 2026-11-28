"""Recognize the initial response frame of a single gh api --include call."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

_CONFLICTING_OPTIONS = {"--include", "--paginate", "--slurp", "--verbose", "--help"}
_STATUS_LINE = re.compile(rb"HTTP/[0-9]+\.[0-9]+ ([1-5][0-9]{2})(?: [^\r\n]*)?\n")


class ResponseFrame(NamedTuple):
    status: int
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
    # gh prints LF on the status and each header, followed by a CRLF blank
    # line. Only this first boundary is relevant. The body may contain it too.
    end = stdout.find(b"\n\r\n", match.end() - 1)
    if end == -1:
        return None
    return ResponseFrame(int(match[1]), end + len(b"\n\r\n"))
