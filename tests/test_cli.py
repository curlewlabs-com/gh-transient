"""The workflow-shell front end to retry.py: what a step sees, and the retry
budget its calls share. The busy line is `gh api`'s."""

from __future__ import annotations

import contextlib
import fcntl
import io
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import IO
from unittest import mock

from gh_transient import GhError
from gh_transient.cli import main, spend
from gh_transient.diagnostic import AttemptTimeout

BUSY = subprocess.CompletedProcess(["gh"], 1, b"", b"gh: Server Error (HTTP 502)\n")
DONE = subprocess.CompletedProcess(["gh"], 0, b"ok\n", b"")


class TestGhRetryCli(unittest.TestCase):
    def run_cli(
        self,
        argv: list[str],
        results: list[subprocess.CompletedProcess[bytes]],
    ) -> tuple[int, bytes, str, mock.MagicMock]:
        raw = io.BytesIO()
        out, err = io.TextIOWrapper(raw), io.StringIO()
        with (
            mock.patch("subprocess.run", side_effect=results) as run,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(argv, sleep=lambda delay: None)
        return code, raw.getvalue(), err.getvalue(), run

    def test_a_refusal_is_an_error_and_a_failed_exit_at_once(self) -> None:
        refused = subprocess.CompletedProcess(
            ["gh"], 1, b"", b"gh: Not Found (HTTP 404)\n"
        )
        code, out, err, run = self.run_cli(["read", "--", "api", "x"], [refused])
        self.assertEqual((code, out, run.call_count), (1, b"", 1))
        self.assertIn("::error::", err)

    def test_status_opt_in_retries_a_framed_503_and_strips_headers(self) -> None:
        header = b"X-Signed-Url: header-canary\r\n\r\n"
        body = b"PK\x03\x04\xff\r\n"
        busy = subprocess.CompletedProcess(
            ["gh"],
            1,
            b"HTTP/1.1 503 Service Unavailable\n" + header,
            b"gh: temporarily unavailable\n",
        )
        done = subprocess.CompletedProcess(
            ["gh"], 0, b"HTTP/1.1 200 OK\n" + header + body, b""
        )
        code, out, err, calls = self.run_cli(
            ["read", "--confirm-http-status", "--", "api", "x"], [busy, done]
        )
        self.assertEqual((code, out, calls.call_count), (0, body, 2))
        for call in calls.call_args_list:
            self.assertEqual(call.args[0], ["gh", "api", "--include", "x"])
        self.assertIn("::warning::", err)
        self.assertIn("HTTP 503", err)
        self.assertNotIn("header-canary", err)

    def test_retry_and_terminal_annotations_omit_child_output_and_argv(self) -> None:
        canary = "signed-url-canary"
        busy = subprocess.CompletedProcess(
            ["gh"], 1, canary.encode(), f"gh: {canary} (HTTP 502)\n".encode()
        )
        code, out, stderr, _ = self.run_cli(
            ["read", "--", canary], [busy, busy, busy, busy]
        )
        self.assertEqual((code, out), (1, b""))
        self.assertIn("::warning::", stderr)
        self.assertIn("::error::", stderr)
        self.assertNotIn(canary, stderr)

    def test_the_bridge_reporter_gets_the_timeout_with_no_shell_annotation(
        self,
    ) -> None:
        # The bridge carries a timeout outcome independently of the shell's exit.
        failures: list[GhError] = []
        waits: list[float] = []
        with (
            mock.patch(
                "subprocess.run", side_effect=subprocess.TimeoutExpired(["gh"], 30)
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = main(
                ["read", "--", "api", "x"],
                sleep=lambda delay: None,
                report_retry=lambda delay, error: waits.append(delay),
                report_failure=failures.append,
            )
        self.assertEqual(code, 1)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(waits, [5, 20, 60])
        self.assertEqual(
            [error.diagnostic.outcome for error in failures], [AttemptTimeout(30_000)]
        )

    def test_the_output_is_the_bytes_gh_wrote(self) -> None:
        # A run's log archive is a zip: decoding it as text, or turning its
        # CRLFs into LFs, hands the caller an archive it cannot open.
        archive = b"PK\x03\x04\xff\xfe\r\n\x00"
        written = subprocess.CompletedProcess(["gh"], 0, archive, b"")
        code, out, _, _ = self.run_cli(["read", "--", "api", "x"], [BUSY, written])
        self.assertEqual((code, out), (0, archive))

    def test_a_failed_output_write_reports_a_fixed_error(self) -> None:
        # Stream errors can mention the bytes that could not be written.
        captured = subprocess.CompletedProcess(
            ["gh"], 0, b"HTTP/1.1 200 OK\n\r\nbody-canary", b""
        )
        with (
            mock.patch("subprocess.run", return_value=captured),
            mock.patch("sys.stdout") as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            stdout.buffer.write.side_effect = OSError("body-canary")
            code = main(["read", "--confirm-http-status", "--", "api", "x"])
        self.assertEqual(code, 1)
        stdout.buffer.write.assert_called_once_with(b"body-canary")
        self.assertEqual(stderr.getvalue(), "::error::gh output could not be written\n")

    def test_text_only_stdout_reports_that_it_cannot_write_binary_output(self) -> None:
        # Decoding to fit a text stream can corrupt a download.
        captured = subprocess.CompletedProcess(
            ["gh"], 0, b"HTTP/1.1 200 OK\n\r\n\xff", b""
        )
        with (
            mock.patch("subprocess.run", return_value=captured),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            code = main(["read", "--confirm-http-status", "--", "api", "x"])
        self.assertEqual((code, stdout.getvalue()), (1, ""))
        self.assertEqual(stderr.getvalue(), "::error::gh output could not be written\n")

    def test_a_stray_byte_in_the_failure_still_reads_as_github_busy(self) -> None:
        # Decoded strictly, the byte would raise in place of the 502 it carries,
        # and a read GitHub only failed to serve would never be re-issued.
        garbled = subprocess.CompletedProcess(
            ["gh"], 1, b"", b"gh: Server Error \xff (HTTP 502)\n"
        )
        code, out, err, run = self.run_cli(["read", "--", "api", "x"], [garbled, DONE])
        self.assertEqual((code, out, run.call_count), (0, b"ok\n", 2))
        self.assertIn("::warning::", err)

    def test_calls_of_one_step_share_its_retry_budget(self) -> None:
        # A scan's reads each run their own process; drawing on one file is what
        # keeps a scan of several records from spending a ladder per record.
        with tempfile.TemporaryDirectory() as tmp:
            budget = Path(tmp) / "retries"
            budget.write_text("1\n")
            argv = ["read", "--budget-file", str(budget), "--", "api", "x"]
            first = self.run_cli(argv, [BUSY, DONE])
            second = self.run_cli(argv, [BUSY])
            self.assertEqual((first[0], first[3].call_count), (0, 2))
            self.assertIn("::warning::", first[2])
            self.assertEqual((second[0], second[3].call_count), (1, 1))
            self.assertEqual(budget.read_text().strip(), "0")

    def test_a_call_in_flight_waits_for_the_budget_another_holds(self) -> None:
        # Calls drawing on one file at once would otherwise both read the last
        # retry and both take it. The other call is let go only once it has
        # reached the lock this test holds, so it can read the count only after
        # the change below - and a spend that took no lock never signals.
        real_flock = fcntl.flock
        reached_lock = threading.Event()

        def flock(fd: int | IO[str], operation: int) -> None:
            reached_lock.set()
            real_flock(fd, operation)

        with tempfile.TemporaryDirectory() as tmp:
            budget = Path(tmp) / "retries"
            budget.write_text("1\n")
            taken: list[bool] = []
            with budget.open("r+") as held:
                real_flock(held, fcntl.LOCK_EX)
                with mock.patch.object(fcntl, "flock", flock):
                    other = threading.Thread(target=lambda: taken.append(spend(budget)))
                    other.start()
                    self.assertTrue(reached_lock.wait(timeout=10))
                    held.seek(0)
                    held.write("0\n")
                    held.truncate()
                    held.flush()
                    real_flock(held, fcntl.LOCK_UN)
                    other.join(timeout=10)
            self.assertFalse(other.is_alive())
            self.assertEqual(taken, [False])
            self.assertEqual(budget.read_text().strip(), "0")


if __name__ == "__main__":
    unittest.main()
