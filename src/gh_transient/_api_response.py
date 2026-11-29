"""Recognize the initial response frame of a single gh api --include call."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

_CONFLICTING_OPTIONS = {"--include", "--paginate", "--slurp", "--verbose", "--help"}
_STATUS_LINE = re.compile(rb"HTTP/[0-9]+\.[0-9]+ ([1-5][0-9]{2})(?: [^\r\n]*)?\n")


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


def has_unprojected_body(args: Sequence[str]) -> bool:
    # A filter can manufacture the exact JSON envelope that gh would otherwise
    # print unmodified for a server error. Treat even ambiguous short options
    # as projected rather than trying to recover the body from their output.
    for arg in args[1:]:
        name = arg.partition("=")[0]
        if name in ("--jq", "--template", "--silent"):
            return False
        if (
            name.startswith("-")
            and not name.startswith("--")
            and any(flag in name for flag in "qt")
        ):
            return False
    return True
