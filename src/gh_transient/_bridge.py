"""Write the bundled interpreter's versioned control channel to TypeScript."""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import IO

from gh_transient._error import GhError
from gh_transient._pages import read_gh_pages
from gh_transient.cli import ATTEMPT_TIMEOUT_SECONDS, spend
from gh_transient.cli import main as read
from gh_transient.diagnostic import AttemptOutcome, Diagnostic, FailureFact

_VERSION = 1
_WIRE_NAMES = {
    "exit_code": "exitCode",
    "limit_ms": "limitMs",
    "certificate_reason": "certificateReason",
    "error_type": "errorType",
    "os_status": "osStatus",
}


def _wire_fields(value: AttemptOutcome | FailureFact) -> dict[str, object]:
    return {_WIRE_NAMES.get(key, key): item for key, item in asdict(value).items()}


def _wire_diagnostic(value: Diagnostic) -> dict[str, object]:
    return {
        "outcome": _wire_fields(value.outcome),
        "facts": [_wire_fields(fact) for fact in value.facts],
        "retryDisposition": value.retry_disposition,
    }


class _Protocol:
    def __init__(self, stream: IO[str]) -> None:
        self._stream = stream

    def _send(self, kind: str, **payload: object) -> None:
        event = {"version": _VERSION, "kind": kind, **payload}
        print(json.dumps(event, allow_nan=False), file=self._stream, flush=True)

    def retry(self, delay: float, error: Exception) -> None:
        # The command retries only a GhError from its own runner.
        assert isinstance(error, GhError)
        self._send(
            "retry",
            delaySeconds=delay,
            message=str(error),
            diagnostic=_wire_diagnostic(error.diagnostic),
        )

    def failure(self, error: GhError) -> None:
        output = error.unsafe_child_output()
        self._send(
            "failure",
            message=str(error),
            diagnostic=_wire_diagnostic(error.diagnostic),
            stdout=base64.b64encode(output.stdout).decode("ascii"),
            stderr=base64.b64encode(output.stderr).decode("ascii"),
        )

    def done(self) -> None:
        self._send("done")

    def pages(self, lengths: list[int]) -> None:
        self._send("pages", lengths=lengths)


def _read_pages(protocol: _Protocol) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget-file", type=Path)
    parser.add_argument("--jq")
    parser.add_argument("endpoint")
    args = parser.parse_args(sys.argv[2:])
    budget: Path | None = args.budget_file
    try:
        pages = read_gh_pages(
            args.endpoint,
            jq=args.jq,
            timeout=ATTEMPT_TIMEOUT_SECONDS,
            may_retry=(lambda: spend(budget)) if budget is not None else None,
            on_retry=protocol.retry,
        )
    except GhError as error:
        protocol.failure(error)
        return 1
    try:
        for page in pages:
            sys.stdout.buffer.write(page)
        sys.stdout.buffer.flush()
    except (AttributeError, OSError, ValueError):
        return 1
    protocol.pages([len(page) for page in pages])
    return 0


def main() -> int:
    # Bun's synchronous subprocess API supplies stdout and stderr pipes.
    # Reserve stdout for the body and keep ordinary stderr (including child
    # processes and interpreter errors) away from the non-inheritable writer.
    with os.fdopen(os.dup(2), "w", encoding="ascii") as stream:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 2)
        protocol = _Protocol(stream)
        if sys.argv[1:2] == ["pages"]:
            return _read_pages(protocol)
        code = read(report_retry=protocol.retry, report_failure=protocol.failure)
        if code == 0:
            protocol.done()
        return code
