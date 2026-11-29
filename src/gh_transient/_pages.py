"""Read a REST collection as separate pages under one attempt and retry budget."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from gh_transient._error import GhError
from gh_transient._page_links import InvalidPaginationLink, initial_page, next_page
from gh_transient.diagnostic import (
    AttemptTimeout,
    CliReason,
    DeadlineExhausted,
    Diagnostic,
    RetryDisposition,
)
from gh_transient.retry import (
    GH_TIMEOUT_SECONDS,
    capture_page,
    invalid_request,
    is_transient_gh_error,
    retry_transient,
    say_retry,
    validate_timeout,
)


@dataclass(frozen=True, slots=True, repr=False)
class _Walk:
    endpoint: str
    jq: str | None
    cwd: Path | None
    env: Mapping[str, str] | None
    timeout: float
    deadline: float | None
    clock: Callable[[], float]

    def __call__(self) -> tuple[bytes, ...]:
        started = self.clock()
        bound = self.timeout
        if self.deadline is not None:
            left = self.deadline - started
            if left <= 0:
                raise GhError(
                    Diagnostic(DeadlineExhausted(), (), RetryDisposition.ORDINARY)
                )
            bound = min(bound, left)

        result = self.capture(started, bound)
        if isinstance(result, GhError):
            # Earlier page bodies and links are only in the capture frame.
            raise result from None
        return result

    def capture(self, started: float, bound: float) -> tuple[bytes, ...] | GhError:
        current = initial_page(self.endpoint)
        if current is None:
            return invalid_request()
        origin = current.origin
        options = () if self.jq is None else (f"--jq={self.jq}",)
        environment = dict(os.environ if self.env is None else self.env)
        # A colorized Link header could be mistaken for the end of a walk.
        if environment.get("CLICOLOR_FORCE", "") not in ("", "0"):
            return invalid_request()
        pages: list[bytes] = []
        seen: set[tuple[str, str]] = set()
        expires_at = started + bound
        while current is not None:
            remaining = expires_at - self.clock()
            if remaining <= 0:
                break
            if current.target in seen:
                return invalid_request(CliReason.INVALID_PAGINATION_LINK)
            seen.add(current.target)
            result = capture_page(
                ("api", current.url, *options),
                cwd=self.cwd,
                env=environment,
                timeout=remaining,
            )
            if isinstance(result, GhError):
                return result
            pages.append(result.body)
            if not result.links:
                current = None
                break
            try:
                current = next_page(b", ".join(result.links), origin)
            except InvalidPaginationLink:
                return invalid_request(CliReason.INVALID_PAGINATION_LINK)
        if current is None and self.clock() < expires_at:
            return tuple(pages)
        return GhError(
            Diagnostic(
                AttemptTimeout(round(bound * 1000)), (), RetryDisposition.ORDINARY
            )
        )


def read_gh_pages(
    endpoint: str,
    *,
    jq: str | None = None,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float = GH_TIMEOUT_SECONDS,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    may_retry: Callable[[], bool] | None = None,
    on_retry: Callable[[float, Exception], None] = say_retry,
    sleep: Callable[[float], None] | None = None,
) -> tuple[bytes, ...]:
    """Read all REST pages from an absolute HTTPS API URL, one body per page."""
    walk = _Walk(endpoint, jq, cwd, env, timeout, deadline, clock)
    del endpoint, jq, cwd, env
    validate_timeout(timeout)
    return retry_transient(
        walk,
        is_transient_gh_error,
        deadline=deadline,
        clock=clock,
        may_retry=may_retry,
        on_retry=on_retry,
        sleep=sleep,
    )
