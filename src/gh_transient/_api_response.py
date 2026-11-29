"""Recognize the initial response frame of a single gh api --include call."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import NamedTuple

_CONFLICTING_OPTIONS = {"--include", "--paginate", "--slurp", "--verbose", "--help"}
_STATUS_LINE = re.compile(rb"HTTP/[0-9]+\.[0-9]+ ([1-5][0-9]{2})(?: [^\r\n]*)?\n")
_VALUE_OPTIONS = {
    "--cache",
    "--field",
    "--header",
    "--hostname",
    "--input",
    "--method",
    "--preview",
    "--raw-field",
}
_SHORT_VALUE_OPTIONS = "FHqXpft"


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


def unprojected_endpoint(args: Sequence[str]) -> str | None:
    """Return the endpoint only when no option can replace the response body."""
    endpoint = None
    tokens = iter(args[1:])
    options = True
    for arg in tokens:
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            if name in ("--jq", "--template", "--silent"):
                return None
            if name in _VALUE_OPTIONS:
                if not equals and next(tokens, None) is None:
                    return None
            elif name != "--allow-escape-sequences":
                return None
        elif options and arg.startswith("-"):
            # The supported short options all consume a value. In an
            # attached value, q and t are data, not further options.
            flag = arg[1:2]
            if not flag or flag not in _SHORT_VALUE_OPTIONS or flag in "qt":
                return None
            if len(arg) == 2 and next(tokens, None) is None:
                return None
        elif endpoint is None:
            endpoint = arg
        else:
            return None
    return endpoint
