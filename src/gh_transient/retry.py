"""Bound how often a caller re-issues a `gh` call GitHub failed to serve.

read_gh repeats reads, and run_gh runs a mutation once. A create, comment or
dispatch that failed may have landed anyway, so a caller using the generic
retry_transient loop owns the decision to repeat the supplied operation.
Which failures count as GitHub not serving the call is classify.py's.
"""

from __future__ import annotations

import errno
import locale
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, overload

from gh_transient._api_response import (
    ResponseFrame,
    has_projection_option,
    include_status,
    response_frame,
    response_headers,
)
from gh_transient._error import GhError, make_error
from gh_transient._evidence import failure_facts
from gh_transient._response_evidence import response_facts
from gh_transient.classify import (
    is_rate_limited,
    names_secondary_rate_limit,
    retry_disposition,
    status_retry_disposition,
)
from gh_transient.diagnostic import (
    AttemptTimeout,
    CliFact,
    CliReason,
    DeadlineExhausted,
    Diagnostic,
    Exited,
    FailureFact,
    HttpFact,
    LaunchFailure,
    LaunchProgram,
    LaunchReason,
    OtherOutcome,
    RateLimitFact,
    RateLimitScope,
    RetryDisposition,
)

# Bound on one `gh` attempt. A call against a stalled socket would otherwise
# hold its job to the job's own timeout, which kills the run rather than
# reporting the read that hung. Short enough that one whole ladder of these
# fits a scheduled job's minutes-long timeout on top of its work, long enough
# for a paginated read that is answering; a caller under a tighter budget
# passes its own.
GH_TIMEOUT_SECONDS = 60

# How long a read waits between attempts, and - one attempt per delay, plus the
# last one with nothing left to wait for - how many it gets. Bounded because
# every caller runs under a runtime budget that kills it rather than reporting
# the read - a workflow job's timeout-minutes, or a cron wrapper's runtime
# guard - and that budget has to hold one full ladder plus an attempt's timeout
# apiece, so a caller sizes its budget from these.
#
# The first two ride out a gateway blip. The third is 60s because GitHub's REST
# best practices say to "wait for at least one minute before retrying" a
# secondary rate limit that names no reset time
# (https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api,
# "Handle rate limit errors appropriately"), so a shorter one would spend the
# attempt with no chance of clearing it - which is also why this is a
# written-out ladder rather than a pure exponential.
#
# The default skips shorter rungs on a named secondary limit so existing
# callers can size their runtime budgets to this ladder alone.
RETRY_DELAYS_SECONDS = (5, 20, 60)
RATE_LIMIT_COOLDOWN_SECONDS = 60


@dataclass(frozen=True, slots=True, repr=False)
class _Invocation:
    # Traceback local renderers should only see the identity of this object.
    args: Sequence[str]
    cwd: Path | None
    stdin: str | None
    env: Mapping[str, str] | None
    forward_stderr: bool
    confirm_http_status: bool
    retry_from_http_status: bool = True


@dataclass(frozen=True, slots=True, repr=False)
class CapturedPage:
    body: bytes
    links: tuple[bytes, ...]


@overload
def _run_once(call: _Invocation, timeout: float, *, text: Literal[True]) -> str: ...
@overload
def _run_once(call: _Invocation, timeout: float, *, text: Literal[False]) -> bytes: ...
def _run_once(call: _Invocation, timeout: float, *, text: bool) -> str | bytes:
    result = _capture(call, timeout, text=text)
    if isinstance(result, GhError):
        # The capture frame owns raw subprocess buffers. Keeping it away
        # from the raise also keeps those bytes out of traceback locals.
        raise result from None
    assert not isinstance(result, CapturedPage)
    return result


def _capture(
    call: _Invocation, timeout: float, *, text: bool, page: bool = False
) -> str | bytes | GhError | CapturedPage:
    args, cwd, stdin, env = call.args, call.cwd, call.stdin, call.env
    confirm_http_status = call.confirm_http_status
    encoding = "utf-8" if not text or sys.flags.utf8_mode else locale.getencoding()
    try:
        sent = None if stdin is None else stdin.encode(encoding)
    except UnicodeError:
        return invalid_request()
    environment = os.environ if env is None else env
    command = args
    if confirm_http_status:
        # A caller can change its list while an attempt is in flight. The
        # guard, child, and stderr attribution must see the same arguments.
        args = tuple(args)
        # Freeze the opt-in environment so the pager guard and the child
        # see the same settings. Default commands inherit as before.
        env = dict(environment)
        environment = env
        included = include_status(args)
        if included is None or environment.get("GH_FORCE_TTY"):
            return invalid_request()
        # Debug output can change the stderr used for the default retry decision.
        env.pop("GH_DEBUG", None)
        env.pop("DEBUG", None)
        command = included
    # gh's explicit setting, even an empty one, overrides legacy DEBUG.
    api_trace = "api" in environment.get("GH_DEBUG", environment.get("DEBUG", ""))
    opaque_stderr = api_trace or bool(environment.get("GH_FORCE_TTY"))
    https_proxy = bool(environment.get("HTTPS_PROXY") or environment.get("https_proxy"))
    try:
        completed = subprocess.run(
            ["gh", *command],
            input=sent,
            capture_output=True,
            timeout=timeout,
            check=False,
            cwd=cwd,
            env=env,
        )
    except OSError as error:
        diagnostic = Diagnostic(
            LaunchFailure(LaunchProgram.GH, _launch_reason(error, cwd), error.errno),
            (),
            RetryDisposition.TERMINAL,
        )
        return make_error(diagnostic, False)
    except subprocess.TimeoutExpired as error:
        stdout = error.stdout or b""
        stderr = error.stderr or b""
        facts = failure_facts(
            args,
            stderr.decode(encoding, errors="replace"),
            None,
            opaque_stderr=opaque_stderr,
            https_proxy=https_proxy,
        )
        # A subprocess timeout has always used the ordinary retry ladder.
        diagnostic = Diagnostic(
            AttemptTimeout(round(timeout * 1000)), facts, RetryDisposition.ORDINARY
        )
        frame = response_frame(stdout) if confirm_http_status else None
        return _attempt_error(diagnostic, stdout, stderr, frame)
    except (ValueError, OverflowError):
        return invalid_request()

    stdout, stderr, code = completed.stdout, completed.stderr, completed.returncode
    del completed
    frame = response_frame(stdout) if confirm_http_status else None
    if code != 0:
        message = stderr.decode(encoding, errors="replace")
        diagnostic = Diagnostic(
            Exited(code),
            failure_facts(
                args,
                message,
                code,
                opaque_stderr=opaque_stderr,
                https_proxy=https_proxy,
            ),
            retry_disposition(message),
        )
        return _attempt_error(
            diagnostic,
            stdout,
            stderr,
            frame,
            api_facts=(
                response_facts(
                    stdout,
                    frame,
                    projected=has_projection_option(args),
                    graphql=len(args) > 1 and args[1] == "graphql",
                )
                if frame is not None
                else ()
            ),
            named_secondary=names_secondary_rate_limit(message),
            retry_from_http_status=call.retry_from_http_status,
        )
    if confirm_http_status:
        if frame is None:
            # Returning an unframed capture could expose response headers.
            del stdout
            return _output_error(b"", stderr, None)
        body = stdout[frame.body_offset :]
        if page:
            headers = response_headers(stdout, frame, {b"link"})
            return CapturedPage(body, tuple(headers.get(b"link", ())))
        stdout = body
    try:
        if call.forward_stderr and stderr:
            captured = stderr.decode(encoding, errors="replace")
            sys.stderr.write(_newlines(captured) if text else captured)
        if text:
            return _newlines(stdout.decode(encoding))
    except (AttributeError, OSError, ValueError):
        # Decoder and stream exceptions can retain data in their messages
        # and attributes. Report a terminal failure outside this frame.
        return _output_error(stdout, stderr, frame)
    return stdout


def capture_page(
    args: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    timeout: float,
) -> CapturedPage | GhError:
    """Capture one framed page without raising with response bytes in scope."""
    result = _capture(
        _Invocation(args, cwd, None, env, False, True), timeout, text=False, page=True
    )
    assert isinstance(result, CapturedPage | GhError)
    return result


def invalid_request(reason: CliReason = CliReason.INVALID_REQUEST) -> GhError:
    return GhError(
        Diagnostic(
            OtherOutcome(),
            (CliFact(reason),),
            RetryDisposition.TERMINAL,
        )
    )


def validate_timeout(timeout: float) -> None:
    if not math.isfinite(timeout) or timeout < 0:
        raise invalid_request(CliReason.INVALID_TIMEOUT) from None


def _output_error(stdout: bytes, stderr: bytes, frame: ResponseFrame | None) -> GhError:
    diagnostic = Diagnostic(
        Exited(0), (CliFact(CliReason.UNCLASSIFIED),), RetryDisposition.TERMINAL
    )
    return _attempt_error(diagnostic, stdout, stderr, frame)


def _attempt_error(
    diagnostic: Diagnostic,
    stdout: bytes,
    stderr: bytes,
    frame: ResponseFrame | None,
    *,
    api_facts: tuple[FailureFact, ...] = (),
    named_secondary: bool = False,
    retry_from_http_status: bool = True,
) -> GhError:
    secondary_limit = RateLimitFact(RateLimitScope.SECONDARY) in api_facts
    if frame is not None:
        facts = (HttpFact(frame.status), *diagnostic.facts, *api_facts)
        if frame.status == 429 and not api_facts:
            facts = (*facts, RateLimitFact(RateLimitScope.UNKNOWN))
        disposition = diagnostic.retry_disposition
        # Header arrival does not complete a timed-out attempt. A 2xx
        # also leaves a failed exit's own reason in control.
        if (
            retry_from_http_status
            and isinstance(diagnostic.outcome, Exited)
            and diagnostic.outcome.exit_code != 0
            and not 200 <= frame.status < 300
        ):
            disposition = status_retry_disposition(
                frame.status,
                secondary_limit=secondary_limit,
            )
            # The private hint skips the short rungs. Confirmed 429s and
            # confirmed secondary 403s both use the same cooldown.
            named_secondary = disposition is RetryDisposition.RATE_LIMIT
        diagnostic = Diagnostic(diagnostic.outcome, facts, disposition)
    # The private writer associates data after the safe constructor runs.
    return GhError._from_capture(  # pyright: ignore[reportPrivateUsage]
        diagnostic,
        stdout,
        stderr,
        named_secondary=named_secondary,
        framed_secondary=not retry_from_http_status and secondary_limit,
    )


def _newlines(value: str) -> str:
    # Match subprocess text mode while retaining exact failure bytes.
    return value.replace("\r\n", "\n").replace("\r", "\n")


def _launch_reason(error: OSError, cwd: Path | None) -> LaunchReason:
    # Both the directory and the executable can appear as "gh" in an errno.
    if cwd is not None and error.filename in (cwd, os.fspath(cwd)):
        return LaunchReason.OTHER
    if error.errno == errno.ENOENT and error.filename == "gh":
        return LaunchReason.MISSING
    if error.errno in (errno.EACCES, errno.EPERM):
        return LaunchReason.PERMISSION_DENIED
    return LaunchReason.OTHER


def run_gh(
    args: Sequence[str],
    *,
    timeout: float = GH_TIMEOUT_SECONDS,
    cwd: Path | None = None,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    forward_stderr: bool = False,
    confirm_http_status: bool = False,
    retry_from_http_status: bool = True,
) -> str:
    """Run `gh` ONCE and return its stdout, raising GhError on any failure.

    The call a mutation makes. `stdin` is written to gh's standard input for
    a body read with `--input -`. Supplying `env` replaces the inherited environment.
    `forward_stderr` passes through warnings from a successful call.
    `confirm_http_status` requests a framed status from a single-response
    gh api invocation and returns its body. The framed child runs with
    `GH_DEBUG` and `DEBUG` cleared. Set `retry_from_http_status=False` to
    retain the CLI retry policy while capturing the framed evidence. A
    secondary-limit fact sets a minimum wait for an authorized retry.
    """
    call = _Invocation(
        args,
        cwd,
        stdin,
        env,
        forward_stderr,
        confirm_http_status,
        retry_from_http_status,
    )
    del args, cwd, stdin, env
    validate_timeout(timeout)
    return _run_once(call, timeout, text=True)


def run_gh_bytes(
    args: Sequence[str],
    *,
    timeout: float = GH_TIMEOUT_SECONDS,
    cwd: Path | None = None,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    forward_stderr: bool = False,
    confirm_http_status: bool = False,
    retry_from_http_status: bool = True,
) -> bytes:
    """run_gh, with gh's stdout returned as the bytes gh wrote.

    For output that is not text, such as a run's log archive, which decoding
    would corrupt. Its failures and its arguments are run_gh's.
    """
    call = _Invocation(
        args,
        cwd,
        stdin,
        env,
        forward_stderr,
        confirm_http_status,
        retry_from_http_status,
    )
    del args, cwd, stdin, env
    validate_timeout(timeout)
    return _run_once(call, timeout, text=False)


def say_retry(delay: float, error: Exception) -> None:
    print(f"retrying in {delay}s: {error}", file=sys.stderr)


def retry_transient[T](
    attempt: Callable[[], T],
    transient: Callable[[Exception], bool],
    *,
    separate_rate_limit_cooldown: bool = False,
    on_retry: Callable[[float, Exception], None] = say_retry,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    may_retry: Callable[[], bool] | None = None,
) -> T:
    """`attempt()`, re-issued on RETRY_DELAYS_SECONDS while `transient` says its
    failure was GitHub not answering.

    `deadline`, a `clock` instant, is a budget several reads share: no wait
    starts that would end past it, so the failure it would have retried
    propagates instead. `may_retry`, asked before each wait, is a count of
    retries several reads share, even across processes: False lets the
    failure propagate too.

    For a caller that keeps its own error type around its own `gh` runner; it
    names which of its errors are transient. A non-transient failure never
    sleeps: waiting on an answer only delays the failure it has already earned.

    By default a failure that names the secondary rate limit skips the delays
    shorter than RATE_LIMIT_COOLDOWN_SECONDS. With
    `separate_rate_limit_cooldown`, a failure classified as a rate limit gets
    one cooldown and extra attempt without spending an ordinary rung. A
    repeated rate-limit reply is final even if ordinary rungs are left.
    For caller-owned exceptions, both modes read gh evidence from a string
    `stderr` attribute. GhError already carries the retry decision. When the
    attempt retains the CLI policy, framed secondary-limit evidence can only
    lengthen the wait after that policy has granted a retry.
    """
    delays = list(RETRY_DELAYS_SECONDS)
    cooldown_available = separate_rate_limit_cooldown
    while delays or cooldown_available:
        try:
            return attempt()
        except Exception as error:
            if not transient(error):
                raise
            rate_limited, cooldown_only = _retry_hints(
                error, separate_rate_limit_cooldown
            )
            if separate_rate_limit_cooldown and rate_limited:
                if not cooldown_available:
                    raise
                cooldown_available = False
                delay = RATE_LIMIT_COOLDOWN_SECONDS
            else:
                if not separate_rate_limit_cooldown and cooldown_only:
                    delays = [
                        delay
                        for delay in delays
                        if delay >= RATE_LIMIT_COOLDOWN_SECONDS
                    ]
                if not delays:
                    raise
                delay = delays.pop(0)
            # A frame can slow a retry without opening a new retry rung.
            if isinstance(error, GhError) and error._framed_secondary_limit:  # pyright: ignore[reportPrivateUsage]
                delay = max(delay, RATE_LIMIT_COOLDOWN_SECONDS)
            if deadline is not None and clock() + delay >= deadline:
                raise
            if may_retry is not None and not may_retry():
                raise
            on_retry(delay, error)
            # Looked up per call rather than bound as the default, so a test that
            # patches time.sleep reaches every caller's ladder.
            (sleep or time.sleep)(delay)
    return attempt()


def _retry_hints(error: Exception, separate_cooldown: bool) -> tuple[bool, bool]:
    if isinstance(error, GhError):
        return (
            error.diagnostic.retry_disposition is RetryDisposition.RATE_LIMIT,
            # The cooldown hint is private to the package.
            error._named_secondary_limit,  # pyright: ignore[reportPrivateUsage]
        )
    stderr = getattr(error, "stderr", "")
    stderr = stderr if isinstance(stderr, str) else ""
    return (
        separate_cooldown and is_rate_limited(stderr),
        not separate_cooldown and names_secondary_rate_limit(stderr),
    )


def is_transient_gh_error(error: Exception) -> bool:
    return isinstance(error, GhError) and error.diagnostic.retry_disposition in (
        RetryDisposition.ORDINARY,
        RetryDisposition.RATE_LIMIT,
    )


def read_gh(
    args: Sequence[str],
    *,
    timeout: float = GH_TIMEOUT_SECONDS,
    cwd: Path | None = None,
    stdin: str | None = None,
    env: Mapping[str, str] | None = None,
    forward_stderr: bool = False,
    confirm_http_status: bool = False,
    on_retry: Callable[[float, Exception], None] = say_retry,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
    may_retry: Callable[[], bool] | None = None,
) -> str:
    """run_gh for a READ, re-issued while its failure says GitHub was busy.

    Every attempt uses the same `stdin`, `env` and `forward_stderr` as run_gh. With a
    `deadline`, each attempt is also cut off by the time left before it, and one
    that would start with none left fails as transient without running.
    """

    call = _Invocation(args, cwd, stdin, env, forward_stderr, confirm_http_status)
    del args, cwd, stdin, env
    validate_timeout(timeout)

    def attempt() -> str:
        bound = timeout
        if deadline is not None:
            left = deadline - clock()
            if left <= 0:
                raise GhError(
                    Diagnostic(DeadlineExhausted(), (), RetryDisposition.ORDINARY)
                )
            bound = min(timeout, left)
        return _run_once(call, bound, text=True)

    return retry_transient(
        attempt,
        is_transient_gh_error,
        on_retry=on_retry,
        sleep=sleep,
        deadline=deadline,
        clock=clock,
        may_retry=may_retry,
    )
