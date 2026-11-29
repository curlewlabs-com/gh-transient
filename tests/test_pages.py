"""Check whole-read pagination through the same subprocess seam as other reads."""

from __future__ import annotations

import subprocess
import traceback
import unittest
from collections.abc import Iterator
from unittest.mock import patch

from gh_transient import GhError, read_gh_pages
from gh_transient.diagnostic import CliFact, CliReason

FIRST = "https://api.github.com/repos/o/r/issues?per_page=7"
SECOND = FIRST + "&page=2"
THIRD = FIRST + "&page=3"


def page(
    body: bytes = b"",
    *,
    status: int = 200,
    following: str | None = None,
    header: bytes = b"",
) -> subprocess.CompletedProcess[bytes]:
    link = b"" if following is None else f'Link: <{following}>; rel="next"\r\n'.encode()
    return subprocess.CompletedProcess(
        ["gh"],
        int(status != 200),
        f"HTTP/2.0 {status}\n".encode() + link + header + b"\r\n" + body,
        b"",
    )


class TestPages(unittest.TestCase):
    def test_pages_keep_their_exact_bytes_and_share_an_attempt_bound(self) -> None:
        clocks: Iterator[float] = iter((100, 100, 101, 105, 106))
        bodies = (b"[1, 2]\r\n", b"", b"HTTP/2.0 404\nX-Fake: row\r\n\r\n\xff")
        with patch(
            "subprocess.run",
            side_effect=[
                page(bodies[0], following=SECOND),
                page(bodies[1], following=THIRD),
                page(bodies[2]),
            ],
        ) as run:
            self.assertEqual(
                read_gh_pages(
                    FIRST, jq=".[]", timeout=8, clock=clocks.__next__, env={}
                ),
                bodies,
            )
        self.assertEqual(
            [call.args[0] for call in run.call_args_list],
            [
                ["gh", "api", "--include", url, "--jq=.[]"]
                for url in (FIRST, SECOND, THIRD)
            ],
        )
        self.assertEqual(
            [call.kwargs["timeout"] for call in run.call_args_list], [8, 7, 3]
        )

    def test_later_retry_restarts_the_read_and_spends_one_retry(self) -> None:
        waits: list[float] = []
        spending: list[None] = []

        def spend() -> bool:
            spending.append(None)
            return len(spending) == 1

        with patch(
            "subprocess.run",
            side_effect=[
                page(b"partial", following=SECOND),
                page(status=502),
                page(b"new first", following=SECOND),
                page(b"second"),
            ],
        ) as run:
            self.assertEqual(
                read_gh_pages(
                    FIRST,
                    sleep=waits.append,
                    clock=lambda: 100,
                    on_retry=lambda _delay, _error: None,
                    may_retry=spend,
                    env={},
                ),
                (b"new first", b"second"),
            )
        self.assertEqual(waits, [5])
        self.assertEqual(spending, [None])
        self.assertEqual(
            [call.args[0][3] for call in run.call_args_list],
            [FIRST, SECOND, FIRST, SECOND],
        )

    def test_later_failure_keeps_only_its_own_status_and_capture(self) -> None:
        for broken, status in (
            (page(b"terminal-body-canary", status=404), 404),
            (
                subprocess.CompletedProcess(
                    ["gh"], 1, b"unframed-terminal-canary", b""
                ),
                None,
            ),
        ):
            # The partial successful body must be absent even from traceback locals.
            with patch(
                "subprocess.run",
                side_effect=[
                    page(
                        b"first-page-body-canary",
                        following=SECOND + "&cursor=first-page-link-canary",
                    ),
                    broken,
                ],
            ):
                try:
                    read_gh_pages(FIRST, may_retry=lambda: False, env={})
                except GhError as error:
                    self.assertEqual(error.diagnostic.confirmed_http_status, status)
                    self.assertEqual(error.unsafe_child_output().stdout, broken.stdout)
                    trace = traceback.TracebackException.from_exception(
                        error, capture_locals=True
                    )
                    for entry in trace.stack:
                        if "gh_transient" in entry.filename:
                            self.assertNotIn("-canary", repr(entry.locals))
                    self.assertNotIn("-canary", str(error))
                else:
                    self.fail("later page returned partial success")

    def test_bad_or_repeated_link_stops_before_the_next_call(self) -> None:
        for header in (
            b"Link: broken\r\n",
            b'Link: <https://example.invalid/page>; rel="next"\r\n',
            b'Link: <https://api.github.com/repos/:owner/issues>; rel="next"\r\n',
            f'Link: <{FIRST}>; rel="next"\r\n'.encode(),
            f'Link: <{SECOND}>; rel="next", <{THIRD}>; rel="next"\r\n'.encode(),
            f'Link: <{SECOND}>; rel="next",\r\n'.encode(),
        ):
            with (
                self.subTest(header=header),
                patch("subprocess.run", return_value=page(header=header)) as run,
                self.assertRaises(GhError) as caught,
            ):
                read_gh_pages(FIRST, env={})
            run.assert_called_once()
            self.assertEqual(
                caught.exception.diagnostic.facts,
                (CliFact(CliReason.INVALID_PAGINATION_LINK),),
            )

    def test_total_attempt_expiry_does_not_inherit_a_prior_success_status(self) -> None:
        for following in (None, SECOND):
            clocks: Iterator[float] = iter((100, 100, 102))
            with (
                self.subTest(following=following),
                patch("subprocess.run", return_value=page(following=following)) as run,
                self.assertRaises(GhError) as caught,
            ):
                read_gh_pages(
                    FIRST,
                    timeout=2,
                    clock=clocks.__next__,
                    may_retry=lambda: False,
                    env={},
                )
            run.assert_called_once()
            self.assertIsNone(caught.exception.diagnostic.confirmed_http_status)
            self.assertIn("timed out after 2000ms", str(caught.exception))

    def test_omitted_page_size_uses_the_gh_paginate_default(self) -> None:
        # A branch named graphql stays a REST commit resource.
        url = "https://api.github.com/repos/o/r/commits/graphql"
        with patch("subprocess.run", return_value=page()) as run:
            self.assertEqual(read_gh_pages(url, env={}), (b"",))
        self.assertEqual(run.call_args.args[0][-1], f"{url}?per_page=100")

    def test_graphql_and_non_https_targets_never_launch(self) -> None:
        for endpoint in (
            "https://api.github.com/graphql",
            "https://enterprise.example/api/graphql",
            "http://api.github.com/issues",
            "https://api.github.com/repos/:owner/:repo/issues",
        ):
            with (
                self.subTest(endpoint=endpoint),
                patch("subprocess.run") as run,
                self.assertRaises(GhError),
            ):
                read_gh_pages(endpoint, env={})
            run.assert_not_called()
