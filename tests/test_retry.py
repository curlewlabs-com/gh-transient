"""The ladder a `gh` read walks when GitHub fails to serve it.

The stderr lines are live `gh` failure shapes; which of them count as busy is
classify.py's, tested in test_classify.py.
"""

from __future__ import annotations

import contextlib
import errno
import io
import subprocess
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path
from unittest import mock

from gh_transient import (
    RETRY_DELAYS_SECONDS,
    GhError,
    is_transient_gh_error,
    read_gh,
    retry_transient,
    run_gh,
    run_gh_bytes,
)
from gh_transient.diagnostic import (
    AttemptTimeout,
    CliFact,
    CliReason,
    DeadlineExhausted,
    Exited,
    LaunchFailure,
    LaunchProgram,
    LaunchReason,
)

READ = ["api", "repos/o/n/actions/runs/1"]


def answers(*stderrs: str) -> list[subprocess.CompletedProcess[bytes]]:
    """One `gh` result per stderr, failing for each non-empty one."""
    return [
        subprocess.CompletedProcess(["gh"], 1 if stderr else 0, b"{}", stderr.encode())
        for stderr in stderrs
    ]


class TestReadGh(unittest.TestCase):
    """The ladder a read walks. Re-issuing the wrong failure costs a wait before
    an abort that was coming anyway; missing a blip costs the caller's whole run,
    a deploy or a daily report."""

    def read(
        self, results: Sequence[subprocess.CompletedProcess[bytes] | Exception]
    ) -> list[float]:
        slept: list[float] = []
        with mock.patch("subprocess.run", side_effect=results):
            read_gh(READ, sleep=slept.append, on_retry=lambda delay, error: None)
        return slept

    def test_a_bad_gateway_is_read_again(self) -> None:
        self.assertEqual(
            self.read(answers("gh: Server Error (HTTP 502)\n", "")),
            [RETRY_DELAYS_SECONDS[0]],
        )

    def test_a_stalled_read_is_read_again(self) -> None:
        # A stalled socket carries no stderr to classify, so only run_gh's
        # timeout branch marks it worth another attempt.
        stalled = subprocess.TimeoutExpired(["gh"], 120)
        self.assertEqual(self.read([stalled, *answers("")]), [RETRY_DELAYS_SECONDS[0]])

    def test_a_secondary_rate_limit_waits_the_minute_github_asks(self) -> None:
        # GitHub asks for at least a minute before retrying a secondary limit;
        # the 5s and 20s rungs would spend attempts it cannot clear in, and a
        # ladder of its own would lengthen every caller's sized worst case.
        limited = (
            "gh: You have exceeded a secondary rate limit. Please wait a few"
            " minutes before you try again. (HTTP 403)\n"
        )
        self.assertEqual(self.read(answers(limited, "")), [60])
        self.assertEqual(
            self.read(answers("gh: Server Error (HTTP 502)\n", limited, "")),
            [RETRY_DELAYS_SECONDS[0], 60],
        )

    def test_only_ghs_stderr_can_name_the_rate_limit(self) -> None:
        # A search of the command would skip the short waits on a blip and fail
        # outright under a deadline shorter than the minute.
        searched = ["issue", "list", "--search", "secondary rate limit"]
        stalled = subprocess.TimeoutExpired(["gh"], 120)
        for results in (
            answers("gh: Server Error (HTTP 502)\n", ""),
            [stalled, *answers("")],
        ):
            slept: list[float] = []
            with mock.patch("subprocess.run", side_effect=results):
                read_gh(searched, sleep=slept.append, on_retry=lambda d, e: None)
            self.assertEqual(slept, [RETRY_DELAYS_SECONDS[0]])

    def test_an_answer_is_reported_at_once(self) -> None:
        slept: list[float] = []
        with (
            mock.patch(
                "subprocess.run", side_effect=answers("gh: Not Found (HTTP 404)")
            ),
            self.assertRaisesRegex(GhError, "retry: terminal"),
        ):
            read_gh(READ, sleep=slept.append)
        self.assertEqual(slept, [])

    def test_a_read_github_keeps_failing_fails_after_the_last_wait(self) -> None:
        # Bounded, so the caller still fails with GitHub's message inside its
        # job's timeout rather than retrying until the job is cancelled.
        slept: list[float] = []
        failures = answers(*["gh: HTTP 500"] * (len(RETRY_DELAYS_SECONDS) + 1))
        with (
            mock.patch("subprocess.run", side_effect=failures),
            self.assertRaisesRegex(GhError, "retry: ordinary"),
        ):
            read_gh(READ, sleep=slept.append, on_retry=lambda delay, error: None)
        self.assertEqual(slept, list(RETRY_DELAYS_SECONDS))


class TestExitCode(unittest.TestCase):
    def test_invalid_attempt_timeouts_are_refused_before_launch(self) -> None:
        # A timeout from an invalid configuration cannot clear on retry.
        for runner in (run_gh, run_gh_bytes, read_gh):
            for timeout in (-1.0, float("-inf"), float("inf"), float("nan")):
                with (
                    self.subTest(runner=runner.__name__, timeout=timeout),
                    mock.patch("subprocess.run") as launch,
                    self.assertRaisesRegex(GhError, "invalid timeout") as caught,
                ):
                    runner(READ, timeout=timeout)
                self.assertFalse(is_transient_gh_error(caught.exception))
                launch.assert_not_called()

    def test_empty_stderr_keeps_distinct_exit_codes(self) -> None:
        # gh forwards shell alias status codes, with or without a reason.
        for code in (1, 2, 4):
            with (
                self.subTest(code=code),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], code, b"", b""),
                ),
                self.assertRaises(GhError) as raised,
            ):
                read_gh(READ)
            self.assertEqual(raised.exception.diagnostic.outcome, Exited(code))
            self.assertEqual(
                raised.exception.diagnostic.facts, (CliFact(CliReason.UNCLASSIFIED),)
            )

    def test_launch_failure_and_timeout_have_no_exit_code(self) -> None:
        for cause, outcome in (
            (
                FileNotFoundError(errno.ENOENT, "missing", "gh"),
                LaunchFailure(LaunchProgram.GH, LaunchReason.MISSING, errno.ENOENT),
            ),
            (subprocess.TimeoutExpired(["gh"], 60), AttemptTimeout(60_000)),
        ):
            with (
                self.subTest(cause=type(cause)),
                mock.patch("subprocess.run", side_effect=cause),
                self.assertRaises(GhError) as raised,
            ):
                run_gh(READ)
            self.assertEqual(raised.exception.diagnostic.outcome, outcome)
            self.assertIsNone(raised.exception.__cause__)
            self.assertIsNone(raised.exception.__context__)

    def test_errno_does_not_name_gh_when_it_can_name_the_cwd(self) -> None:
        for code in (errno.ENOENT, errno.EACCES):
            with (
                self.subTest(code=code),
                mock.patch(
                    "subprocess.run", side_effect=OSError(code, "fixture", "gh")
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(READ, cwd=Path("gh"))
            self.assertEqual(
                caught.exception.diagnostic.outcome,
                LaunchFailure(LaunchProgram.GH, LaunchReason.OTHER, code),
            )


class TestSeparateCooldown(unittest.TestCase):
    def setUp(self) -> None:
        self.slept: list[float] = []

    def test_a_429_can_recover_before_or_after_ordinary_retries(self) -> None:
        # Neither budget may consume the other, even on the last ordinary try.
        limited, busy = "gh: HTTP 429", "gh: HTTP 502"
        for stderrs, waits in (
            ((limited, busy, ""), [60, 5]),
            ((busy, busy, busy, limited, ""), [5, 20, 60, 60]),
        ):
            with self.subTest(stderrs=stderrs):
                self.assertEqual(self.retry(*stderrs), "{}")
                self.assertEqual(self.slept, waits)

    def test_a_second_429_stops_even_with_ordinary_retries_left(self) -> None:
        with self.assertRaisesRegex(GhError, "retry: rate_limit"):
            self.retry("gh: HTTP 429", "gh: Too Many Requests (HTTP 429)")
        self.assertEqual(self.slept, [60])

    def test_only_a_secondary_limit_403_gets_the_cooldown(self) -> None:
        secondary = "gh: You have exceeded a secondary rate limit (HTTP 403)"
        self.assertEqual(self.retry(secondary, ""), "{}")
        self.assertEqual(self.slept, [60])

        with self.assertRaisesRegex(GhError, "retry: terminal"):
            self.retry("gh: Forbidden (HTTP 403)")
        self.assertEqual(self.slept, [])

    def test_the_deadline_and_shared_budget_can_each_deny_the_cooldown(self) -> None:
        for deadline, may_retry in ((160.0, None), (None, lambda: False)):
            with (
                self.subTest(deadline=deadline),
                self.assertRaisesRegex(GhError, "retry: rate_limit"),
            ):
                self.retry("gh: HTTP 429", deadline=deadline, may_retry=may_retry)
            self.assertEqual(self.slept, [])

    def retry(
        self,
        *stderrs: str,
        deadline: float | None = None,
        may_retry: Callable[[], bool] | None = None,
    ) -> str:
        self.slept.clear()
        with mock.patch("subprocess.run", side_effect=answers(*stderrs)):
            return retry_transient(
                lambda: run_gh(READ),
                is_transient_gh_error,
                separate_rate_limit_cooldown=True,
                sleep=self.slept.append,
                on_retry=lambda delay, error: None,
                deadline=deadline,
                may_retry=may_retry,
                clock=lambda: 100.0,
            )


class TestInputAndEnvironment(unittest.TestCase):
    """What a read sends gh besides its arguments. A retried read that dropped
    its body would ask GitHub a different question than the first attempt did,
    and one that dropped its environment would ask it as someone else."""

    def test_every_attempt_of_a_read_sends_its_standard_input(self) -> None:
        body = '{"query": "query { viewer { login } }"}'
        with mock.patch(
            "subprocess.run", side_effect=answers("gh: HTTP 502\n", "")
        ) as run:
            read_gh(
                ["api", "graphql", "--input", "-"],
                stdin=body,
                sleep=lambda delay: None,
                on_retry=lambda delay, error: None,
            )
        self.assertEqual(
            [call.kwargs["input"] for call in run.call_args_list], [body.encode()] * 2
        )

    def test_every_attempt_of_a_read_runs_under_the_given_environment(self) -> None:
        environment = {"GH_TOKEN": "a-token-of-its-own", "PATH": "/usr/bin"}
        with mock.patch(
            "subprocess.run", side_effect=answers("gh: HTTP 502\n", "")
        ) as run:
            read_gh(
                READ,
                env=environment,
                sleep=lambda delay: None,
                on_retry=lambda delay, error: None,
            )
        self.assertEqual(
            [call.kwargs["env"] for call in run.call_args_list], [environment] * 2
        )

    def test_a_read_given_neither_inherits_both(self) -> None:
        # None is subprocess.run's own default for each: no standard input,
        # and this process's environment.
        with mock.patch("subprocess.run", side_effect=answers("")) as run:
            read_gh(READ)
        self.assertIsNone(run.call_args.kwargs["input"])
        self.assertIsNone(run.call_args.kwargs["env"])

    def test_a_bytes_call_sends_its_standard_input_as_utf8(self) -> None:
        # Without text mode subprocess.run refuses a str input, so the body
        # has to arrive encoded.
        result = subprocess.CompletedProcess(["gh"], 0, b"archive", b"")
        with mock.patch("subprocess.run", return_value=result) as run:
            run_gh_bytes(["api", "graphql", "--input", "-"], stdin="caf\u00e9")
        self.assertEqual(run.call_args.kwargs["input"], "caf\u00e9".encode())


class TestForwardedStderr(unittest.TestCase):
    """What gh printed, passed on to the caller's own stderr when asked. A
    capture that kept it would hide a warning on a call that succeeded.
    Failed attempts are reported through the safe retry diagnostic."""

    def forwarded(
        self,
        results: Sequence[subprocess.CompletedProcess[bytes] | Exception],
        forward_stderr: bool = False,
    ) -> str:
        printed = io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=results),
            contextlib.redirect_stderr(printed),
        ):
            read_gh(
                READ,
                sleep=lambda delay: None,
                on_retry=lambda delay, error: None,
                forward_stderr=forward_stderr,
            )
        return printed.getvalue()

    def test_only_successful_stderr_is_passed_on_when_asked(self) -> None:
        results = [
            subprocess.CompletedProcess(["gh"], 1, b"", b"gh: HTTP 502\n"),
            subprocess.CompletedProcess(["gh"], 0, b"{}", b"warning: deprecated\n"),
        ]
        self.assertEqual(
            self.forwarded(results, forward_stderr=True),
            "warning: deprecated\n",
        )

    def test_nothing_is_passed_on_unless_asked(self) -> None:
        results = [subprocess.CompletedProcess(["gh"], 0, b"{}", b"warning\n")]
        self.assertEqual(self.forwarded(results), "")

    def test_a_stalled_attempts_partial_stderr_stays_private(self) -> None:
        stalled = subprocess.TimeoutExpired(["gh"], 60, stderr=b"partial\n")
        results: list[subprocess.CompletedProcess[bytes] | Exception] = [
            stalled,
            subprocess.CompletedProcess(["gh"], 0, b"{}", b""),
        ]
        self.assertEqual(self.forwarded(results, forward_stderr=True), "")


class TestSharedDeadline(unittest.TestCase):
    """A deadline several reads share: the render or loop above them has one
    budget, and a ladder apiece would spend several."""

    def test_no_wait_starts_past_the_deadline(self) -> None:
        slept: list[float] = []
        with (
            mock.patch("subprocess.run", side_effect=answers("gh: HTTP 502")),
            self.assertRaisesRegex(GhError, "retry: ordinary"),
        ):
            read_gh(
                READ,
                sleep=slept.append,
                on_retry=lambda delay, error: None,
                deadline=103.0,
                clock=lambda: 100.0,
            )
        self.assertEqual(slept, [])

    def test_an_attempt_is_cut_off_by_the_time_left(self) -> None:
        with mock.patch("subprocess.run", side_effect=answers("")) as run:
            read_gh(READ, deadline=110.0, clock=lambda: 100.0)
        self.assertEqual(run.call_args.kwargs["timeout"], 10.0)

    def test_a_spent_deadline_runs_nothing(self) -> None:
        with (
            mock.patch("subprocess.run") as run,
            self.assertRaises(GhError) as raised,
        ):
            read_gh(READ, deadline=100.0, clock=lambda: 100.0)
        self.assertEqual(raised.exception.diagnostic.outcome, DeadlineExhausted())
        self.assertTrue(is_transient_gh_error(raised.exception))
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
