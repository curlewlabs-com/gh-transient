"""The single-response status opt-in through the normal runners."""

from __future__ import annotations

import subprocess
import traceback
import unittest
from collections.abc import Callable
from functools import partial
from unittest import mock

from gh_transient import GhError, RetryDisposition, read_gh, run_gh, run_gh_bytes
from gh_transient.diagnostic import (
    AttemptTimeout,
    CliFact,
    CliReason,
    Exited,
    OtherOutcome,
    RateLimitFact,
    RateLimitScope,
)

READ = ["api", "repos/OWNER/REPO/actions/runs/42", "--jq", ".id"]


def frame(line: bytes, body: bytes = b"") -> bytes:
    return line + b"Content-Type: application/json\r\n\r\n" + body


HEADER_CANARY = "https://example.invalid/log?signature=header-canary"
ARGV_CANARY = "argv-canary"
BODY_CANARY = b"body-canary\xff"
STDERR_CANARY = b"stderr-canary\n"
ENV_CANARY = "environment-canary"
INPUT_CANARY = "stdin-canary"
FRAME_WITH_CANARY = (
    b"HTTP/1.0 200 OK\nContent-Type: application/octet-stream\r\n"
    + f"X-Download-URL: {HEADER_CANARY}\r\n\r\n".encode()
    + BODY_CANARY
)


class TestTracebackBoundary(unittest.TestCase):
    def test_header_and_body_stay_out_of_the_decode_failure_traceback(self) -> None:
        # The CLI exited successfully. A decoder error would ordinarily keep
        # the failed bytes in both its object and the capture frame.
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["gh"], 0, FRAME_WITH_CANARY, STDERR_CANARY
            ),
        ):
            error = self.caught_failure(
                lambda: run_gh(
                    ["api", ARGV_CANARY],
                    confirm_http_status=True,
                    stdin=INPUT_CANARY,
                    env={"GH_TOKEN": ENV_CANARY},
                )
            )
        self.assertEqual(error.diagnostic.outcome, Exited(0))
        self.assertEqual(error.diagnostic.confirmed_http_status, 200)
        self.assertEqual(error.diagnostic.retry_disposition, RetryDisposition.TERMINAL)
        self.assertEqual(error.unsafe_child_output(), (BODY_CANARY, STDERR_CANARY))

    def test_failed_stderr_forwarding_also_drops_the_header_frame(self) -> None:
        with (
            mock.patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["gh"], 0, FRAME_WITH_CANARY, STDERR_CANARY
                ),
            ),
            mock.patch("sys.stderr.write", side_effect=OSError("stderr-canary")),
        ):
            error = self.caught_failure(
                lambda: run_gh(
                    ["api", ARGV_CANARY],
                    confirm_http_status=True,
                    forward_stderr=True,
                )
            )
        self.assertEqual(error.diagnostic.outcome, Exited(0))
        self.assertEqual(error.diagnostic.confirmed_http_status, 200)
        self.assertEqual(error.unsafe_child_output(), (BODY_CANARY, STDERR_CANARY))

    def test_default_failure_traceback_has_no_arguments_or_capture(self) -> None:
        with mock.patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["gh"], 1, BODY_CANARY, STDERR_CANARY
            ),
        ):
            error = self.caught_failure(
                lambda: read_gh(
                    ["api", ARGV_CANARY],
                    stdin=INPUT_CANARY,
                    env={"GH_TOKEN": ENV_CANARY},
                )
            )
        self.assertEqual(error.diagnostic.outcome, Exited(1))
        self.assertIsNone(error.diagnostic.confirmed_http_status)
        self.assertEqual(error.unsafe_child_output(), (BODY_CANARY, STDERR_CANARY))

    def caught_failure(self, attempt: Callable[[], str]) -> GhError:
        # Keep the fixture bytes out of the caller frame as well so the
        # assertion checks every retained frame, including this boundary.
        try:
            attempt()
        except GhError as error:
            trace = traceback.TracebackException.from_exception(
                error, capture_locals=True
            )
            self.assertIsNone(error.__cause__)
            self.assertIsNone(error.__context__)
            surfaces = (str(error), repr(error), "".join(trace.format(chain=True)))
            for marker in (
                HEADER_CANARY,
                ARGV_CANARY,
                "body-canary",
                "stderr-canary",
                ENV_CANARY,
                INPUT_CANARY,
            ):
                for surface in surfaces:
                    self.assertNotIn(marker, surface)
                for entry in trace.stack:
                    self.assertNotIn(marker, repr(entry.locals))
            return error
        self.fail("expected GhError")


class TestConfirmedStatus(unittest.TestCase):
    def test_an_attempt_attributes_stderr_to_the_arguments_it_launched(self) -> None:
        # Reusing the caller's list for another command while gh runs must
        # not make a failure of this API call look like an alias failure.
        args = list(READ)

        def launch(
            command: list[str], **_options: object
        ) -> subprocess.CompletedProcess[bytes]:
            self.assertEqual(command, ["gh", "api", "--include", *READ[1:]])
            args[:] = ["some-alias"]
            return subprocess.CompletedProcess(
                command, 1, frame(b"HTTP/1.0 200 OK\n"), b"cannot iterate over: null\n"
            )

        with (
            mock.patch("subprocess.run", side_effect=launch),
            self.assertRaises(GhError) as caught,
        ):
            run_gh(args, env={}, confirm_http_status=True)
        self.assertIn(
            CliFact(CliReason.OUTPUT_FILTER_FAILED), caught.exception.diagnostic.facts
        )

    def test_unavailable_stderr_is_a_terminal_output_failure(self) -> None:
        with (
            mock.patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["gh"], 0, FRAME_WITH_CANARY, STDERR_CANARY
                ),
            ),
            mock.patch("sys.stderr", None),
            self.assertRaises(GhError) as caught,
        ):
            run_gh(READ, forward_stderr=True, confirm_http_status=True)
        error = caught.exception
        self.assertEqual(error.diagnostic.retry_disposition, RetryDisposition.TERMINAL)
        self.assertEqual(error.diagnostic.confirmed_http_status, 200)
        self.assertEqual(error.unsafe_child_output(), (BODY_CANARY, STDERR_CANARY))

    def test_jq_only_missing_run_requires_the_status_frame(self) -> None:
        # These two gh --jq failures echo the same stderr. Only the status
        # line on the opt-in path distinguishes the actual replies.
        stderr = b"gh: Not Found (HTTP 404)\n"
        for status, body, included in (
            (
                404,
                b'{"message":"Not Found"}',
                (
                    b"HTTP/1.0 404 Not Found\nContent-Length: 23\r\n"
                    b"Content-Type: application/json\r\n\r\n"
                    b'{"message":"Not Found"}'
                ),
            ),
            (
                422,
                b'{"errors":"Not Found (HTTP 404)"}',
                (
                    b"HTTP/1.0 422 Unprocessable Content\nContent-Length: 33\r\n"
                    b"Content-Type: application/json\r\n\r\n"
                    b'{"errors":"Not Found (HTTP 404)"}'
                ),
            ),
        ):
            for confirm in (False, True):
                stdout = included if confirm else body
                with (
                    self.subTest(status=status, confirm=confirm),
                    mock.patch(
                        "subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            ["gh"], 1, stdout, stderr
                        ),
                    ) as run,
                    self.assertRaises(GhError) as caught,
                ):
                    read_gh(READ, confirm_http_status=confirm, env={})
                error = caught.exception
                self.assertEqual(error.diagnostic.outcome, Exited(1))
                self.assertEqual(
                    error.diagnostic.confirmed_http_status, status if confirm else None
                )
                self.assertEqual(
                    error.diagnostic.retry_disposition, RetryDisposition.TERMINAL
                )
                self.assertEqual(error.unsafe_child_output(), (stdout, stderr))
                expected = (
                    ["gh", "api", "--include", *READ[1:]] if confirm else ["gh", *READ]
                )
                self.assertEqual(run.call_args.args[0], expected)
                run.assert_called_once()

    def test_confirmed_status_controls_the_retry_ladder(self) -> None:
        # A text-only 503 was previously terminal. A text hint from an
        # actual 422 or a jq failure after a 200 must not trigger retries.
        for line, stderr, retry in (
            (
                b"HTTP/1.1 503 Service Unavailable\n",
                b"gh: temporarily unavailable\n",
                RetryDisposition.ORDINARY,
            ),
            (
                b"HTTP/1.1 429 Too Many Requests\n",
                b"gh: Not Found (HTTP 404)\n",
                RetryDisposition.RATE_LIMIT,
            ),
            (
                b"HTTP/1.1 403 Forbidden\n",
                b"gh: You have exceeded a secondary rate limit. (HTTP 403)\n",
                RetryDisposition.TERMINAL,
            ),
            (
                b"HTTP/1.1 422 Unprocessable Content\n",
                b"gh: Busy (HTTP 503)\n",
                RetryDisposition.TERMINAL,
            ),
            (
                b"HTTP/1.1 200 OK\n",
                b"error: jq data error\nHTTP 404: Not Found (https://example.invalid/path)\n",
                RetryDisposition.TERMINAL,
            ),
            (
                b"HTTP/1.1 200 OK\n",
                b"gh: Something went wrong while executing your query\n",
                RetryDisposition.ORDINARY,
            ),
        ):
            waits: list[float] = []
            failed = subprocess.CompletedProcess(["gh"], 1, frame(line), stderr)
            done = subprocess.CompletedProcess(
                ["gh"], 0, frame(b"HTTP/2.0 200 OK\n", b"42\n"), b""
            )
            with (
                self.subTest(line=line, stderr=stderr),
                mock.patch("subprocess.run", side_effect=[failed, done]),
            ):
                if retry is RetryDisposition.TERMINAL:
                    with self.assertRaises(GhError) as caught:
                        read_gh(
                            READ, confirm_http_status=True, env={}, sleep=waits.append
                        )
                    self.assertEqual(
                        caught.exception.diagnostic.retry_disposition, retry
                    )
                    self.assertEqual(waits, [])
                else:
                    on_retry = mock.Mock()
                    self.assertEqual(
                        read_gh(
                            READ,
                            confirm_http_status=True,
                            env={},
                            sleep=waits.append,
                            on_retry=on_retry,
                        ),
                        "42\n",
                    )
                    on_retry.assert_called_once()
                    error = on_retry.call_args.args[1]
                    assert isinstance(error, GhError)
                    self.assertEqual(error.diagnostic.retry_disposition, retry)
                    if retry is RetryDisposition.RATE_LIMIT:
                        self.assertIn(
                            RateLimitFact(RateLimitScope.UNKNOWN),
                            error.diagnostic.facts,
                        )
                    self.assertEqual(
                        waits, [60 if retry is RetryDisposition.RATE_LIMIT else 5]
                    )

    def test_failed_framed_success_keeps_the_default_retry_decision(self) -> None:
        # A 2xx frame can arrive before the decoder or the stream fails.
        args = READ[:2]
        settings = {"GH_DEBUG": "1", "DEBUG": "1", "GH_TOKEN": "synthetic"}
        body = b'{"id":'
        for stderr, delays in (
            (b"unexpected end of JSON input\n", [5]),
            (b"unexpected EOF\n", []),
        ):
            for confirm in (False, True):
                stdout = frame(b"HTTP/2.0 200 OK\n", body) if confirm else body
                done = frame(b"HTTP/2.0 200 OK\n", b"{}") if confirm else b"{}"
                waits: list[float] = []
                with (
                    self.subTest(stderr=stderr, confirm=confirm),
                    mock.patch(
                        "subprocess.run",
                        side_effect=[
                            subprocess.CompletedProcess(["gh"], 1, stdout, stderr),
                            subprocess.CompletedProcess(["gh"], 0, done, b""),
                        ],
                    ) as child,
                ):
                    read = partial(
                        read_gh,
                        args,
                        confirm_http_status=confirm,
                        env=settings,
                        sleep=waits.append,
                    )
                    if delays:
                        self.assertEqual(read(), "{}")
                    else:
                        with self.assertRaises(GhError) as caught:
                            read()
                        diagnostic = caught.exception.diagnostic
                        self.assertEqual(
                            diagnostic.confirmed_http_status, 200 if confirm else None
                        )
                        self.assertEqual(
                            diagnostic.retry_disposition, RetryDisposition.TERMINAL
                        )
                    self.assertEqual(waits, delays)
                    self.assertEqual(child.call_count, len(delays) + 1)
                    expected = {"GH_TOKEN": "synthetic"} if confirm else settings
                    for call in child.call_args_list:
                        self.assertEqual(call.kwargs["env"], expected)
        self.assertEqual(
            settings, {"GH_DEBUG": "1", "DEBUG": "1", "GH_TOKEN": "synthetic"}
        )

    def test_confirmed_429_waits_by_status_without_a_scope(self) -> None:
        throttled = subprocess.CompletedProcess(
            ["gh"],
            1,
            frame(b"HTTP/1.1 429 Too Many Requests\n"),
            b"gh: You have exceeded a secondary rate limit. (HTTP 429)\n",
        )
        done = subprocess.CompletedProcess(
            ["gh"], 0, frame(b"HTTP/1.1 200 OK\n", b"42\n"), b""
        )
        waits: list[float] = []
        on_retry = mock.Mock()
        with mock.patch("subprocess.run", side_effect=[throttled, done]):
            self.assertEqual(
                read_gh(
                    READ,
                    confirm_http_status=True,
                    env={},
                    sleep=waits.append,
                    on_retry=on_retry,
                ),
                "42\n",
            )
        self.assertEqual(waits, [60])
        error = on_retry.call_args.args[1]
        assert isinstance(error, GhError)
        self.assertIn(RateLimitFact(RateLimitScope.UNKNOWN), error.diagnostic.facts)

    def test_success_returns_all_body_bytes_after_the_first_frame(self) -> None:
        # A binary response can contain status-looking bytes and another
        # delimiter. A 204 has no response body at all.
        args = ["api", "https://example.invalid/log", "--allow-escape-sequences"]
        body = b"HTTP/1.1 404 Body\nX-Fake: payload\n\r\n\x00\xff"
        for line, payload in (
            (b"HTTP/2.0 200 OK\n", body),
            (b"HTTP/2.0 204 No Content\n", b""),
        ):
            with (
                self.subTest(line=line),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["gh"], 0, frame(line, payload), b""
                    ),
                ),
            ):
                self.assertEqual(
                    run_gh_bytes(args, confirm_http_status=True, env={}), payload
                )

    def test_incompatible_modes_fail_before_launch(self) -> None:
        for args, env in (
            (["issue", "list"], {}),
            ([*READ, "--paginate"], {}),
            ([*READ, "--verbose"], {}),
            ([*READ, "--include=false"], {}),
            ([*READ, "-i"], {}),
            (READ, {"GH_FORCE_TTY": "100", "GH_PAGER": "head -n 1"}),
        ):
            with (
                self.subTest(args=args, env=env),
                mock.patch("subprocess.run") as run,
                self.assertRaises(GhError) as caught,
            ):
                run_gh_bytes(args, confirm_http_status=True, env=env)
            run.assert_not_called()
            self.assertEqual(caught.exception.diagnostic.outcome, OtherOutcome())
            self.assertEqual(
                caught.exception.diagnostic.facts, (CliFact(CliReason.INVALID_REQUEST),)
            )

    def test_success_with_incomplete_frame_fails_closed(self) -> None:
        incomplete = b"HTTP/1.1 200 OK\nX-Signed-Url: header-canary\n"
        with (
            mock.patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(["gh"], 0, incomplete, b""),
            ),
            self.assertRaises(GhError) as caught,
        ):
            run_gh_bytes(READ, confirm_http_status=True, env={})
        self.assertIsNone(caught.exception.diagnostic.confirmed_http_status)
        self.assertNotIn("header-canary", str(caught.exception))

    def test_timeout_outcome_controls_retry_with_confirmed_headers(self) -> None:
        # A live gh 2.103.3 capture had a complete 200 header before the body
        # stalled. The other statuses show that header precedence cannot
        # change the timeout's ordinary disposition in either direction.
        for status, header in (
            (
                200,
                (
                    b"HTTP/1.0 200 OK\nContent-Length: 20\r\n"
                    b"Content-Type: application/json\r\n\r\n"
                ),
            ),
            (429, frame(b"HTTP/1.1 429 Too Many Requests\n")),
            (503, frame(b"HTTP/1.1 503 Service Unavailable\n")),
        ):
            stalled = subprocess.TimeoutExpired(["gh"], 1, output=header)
            done = subprocess.CompletedProcess(
                ["gh"], 0, frame(b"HTTP/2.0 200 OK\n", b"42\n"), b""
            )
            waits: list[float] = []
            on_retry = mock.Mock()
            with (
                self.subTest(status=status),
                mock.patch("subprocess.run", side_effect=[stalled, done]),
            ):
                self.assertEqual(
                    read_gh(
                        READ,
                        confirm_http_status=True,
                        env={},
                        timeout=1,
                        sleep=waits.append,
                        on_retry=on_retry,
                    ),
                    "42\n",
                )
            self.assertEqual(waits, [5])
            on_retry.assert_called_once()
            error = on_retry.call_args.args[1]
            assert isinstance(error, GhError)
            self.assertEqual(error.diagnostic.outcome, AttemptTimeout(1000))
            self.assertEqual(error.diagnostic.confirmed_http_status, status)
            self.assertEqual(
                error.diagnostic.retry_disposition, RetryDisposition.ORDINARY
            )
            self.assertEqual(error.unsafe_child_output(), (header, b""))
