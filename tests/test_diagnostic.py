"""Failure evidence and its raw-output boundary at the Python entry points."""

from __future__ import annotations

import contextlib
import errno
import io
import pickle
import subprocess
import traceback
import unittest
from pathlib import Path
from unittest import mock

from gh_transient import (
    GhError,
    is_transient_gh_error,
    read_gh,
    retry_transient,
    run_gh,
)
from gh_transient._evidence import failure_facts
from gh_transient.diagnostic import (
    AttemptTimeout,
    AuthFact,
    AuthReason,
    CertificateReason,
    CliFact,
    CliReason,
    Exited,
    FailureFact,
    LaunchFailure,
    LaunchProgram,
    LaunchReason,
    RetryDisposition,
    TransportFact,
    TransportReason,
)

UNCLASSIFIED = CliFact(CliReason.UNCLASSIFIED)
READ = ["api", "repos/OWNER/REPO/actions/runs/42", "--jq", ".id"]
URL = "https://example.invalid/log?signature=signed-url-canary"
TLS = f'Get "{URL}": tls: failed to verify certificate: x509: OSStatus -26276\n'
CERTIFICATE = TransportFact(
    TransportReason.TLS_CERTIFICATE, CertificateReason.PLATFORM_TRUST, -26276
)


class TestDiagnostic(unittest.TestCase):
    def test_jq_only_missing_run_evidence_is_ambiguous(self) -> None:
        # gh api --jq .id with real HTTP 404 and 422. A jq error from a
        # successful HTTP response can also carry a status-shaped line.
        not_found = b"gh: Not Found (HTTP 404)\n"
        for jq, stdout, stderr in (
            (".id", b'{"message":"Not Found"}', not_found),
            (".id", b'{"errors":"Not Found (HTTP 404)"}', not_found),
            (
                "error(.detail)",
                b"",
                b"error: jq data error\nHTTP 404: Not Found (https://example.invalid/path)\n",
            ),
        ):
            args = [*READ[:-1], jq]
            with (
                self.subTest(jq=jq, stdout=stdout),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], 1, stdout, stderr),
                ) as run,
                self.assertRaises(GhError) as caught,
            ):
                read_gh(args)
            self.assertEqual(caught.exception.diagnostic.outcome, Exited(1))
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))
            self.assertEqual(caught.exception.unsafe_child_output(), (stdout, stderr))
            self.assertEqual(run.call_args.args[0], ["gh", *args])

    def test_trace_and_external_pager_can_imitate_cli_evidence(self) -> None:
        for env, expected in (
            ({"GH_DEBUG": "verbose,api"}, UNCLASSIFIED),
            ({"DEBUG": "api"}, UNCLASSIFIED),
            ({"GH_FORCE_TTY": "100"}, UNCLASSIFIED),
            ({"GH_DEBUG": "", "DEBUG": "api"}, CERTIFICATE),
        ):
            for result in (
                subprocess.CompletedProcess(["gh"], 1, b"", TLS.encode()),
                subprocess.TimeoutExpired(["gh"], 1, stderr=TLS.encode()),
            ):
                with (
                    self.subTest(env=env, result=result),
                    mock.patch("subprocess.run", side_effect=[result]),
                    self.assertRaises(GhError) as caught,
                ):
                    run_gh(READ, env=env, timeout=1)
                self.assertEqual(caught.exception.diagnostic.facts, (expected,))

    def test_delegated_timeout_keeps_helper_stderr_unclassified(self) -> None:
        # A real gh issue list --web relayed this line from a fixture browser.
        stderr = TLS.encode()
        for args in (
            ["issue", "list", "--web", "--repo", "OWNER/REPO"],
            ["issue", "comment", "42", "-e"],
            ["pr", "comment", "42", "--editor"],
        ):
            with (
                self.subTest(args=args),
                mock.patch(
                    "subprocess.run",
                    side_effect=subprocess.TimeoutExpired(["gh"], 2, stderr=stderr),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(args, timeout=2, env={})
            self.assertEqual(caught.exception.diagnostic.outcome, AttemptTimeout(2000))
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))
            self.assertEqual(caught.exception.unsafe_child_output(), (b"", stderr))
            self.assertTrue(is_transient_gh_error(caught.exception))

    def test_response_text_and_non_native_commands_cannot_supply_auth(self) -> None:
        # gh api --silent gives the same bytes and exit for HTTP 401
        # message and HTTP 422 free-form errors. Neither establishes cause.
        credentials = b"gh: Bad credentials (HTTP 401)\n"
        setup = b"gh: To use GitHub CLI in automation, set the GH_TOKEN environment variable.\n"
        for producer, args, stderr, code, reason in (
            ("HTTP 401", ["api", "user", "--silent"], credentials, 1, UNCLASSIFIED),
            ("HTTP 422", ["api", "user", "--silent"], credentials, 1, UNCLASSIFIED),
            ("alias", ["fixture-auth"], setup, 4, UNCLASSIFIED),
            ("extension", ["fixture-extension"], setup, 4, UNCLASSIFIED),
            (
                "native preflight",
                ["issue", "list"],
                setup,
                4,
                AuthFact(AuthReason.CLI_CREDENTIALS_MISSING),
            ),
            ("ordinary failure", ["issue", "list"], setup, 1, UNCLASSIFIED),
        ):
            with (
                self.subTest(producer=producer),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], code, b"", stderr),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(args, env={})
            self.assertEqual(caught.exception.diagnostic.outcome, Exited(code))
            self.assertEqual(caught.exception.diagnostic.facts, (reason,))

    def test_native_transport_and_request_capture_table(self) -> None:
        certificate_prefix = "tls: failed to verify certificate: x509: "
        for detail, fact in (
            ("tls: failed to verify certificate: x509: OSStatus -26276", CERTIFICATE),
            (
                "dial tcp 192.0.2.1:443: connect: connection refused",
                TransportFact(TransportReason.CONNECTION_REFUSED),
            ),
            (
                "read tcp 192.0.2.1:443: read: connection reset by peer",
                TransportFact(TransportReason.CONNECTION_RESET),
            ),
            (
                "dial tcp 192.0.2.1:443: i/o timeout",
                TransportFact(TransportReason.NETWORK_TIMEOUT),
            ),
            (
                "dial tcp 192.0.2.1:443: connect: operation timed out",
                TransportFact(TransportReason.NETWORK_TIMEOUT),
            ),
            (
                "net/http: TLS handshake timeout",
                TransportFact(TransportReason.TLS_HANDSHAKE_TIMEOUT),
            ),
            (
                "remote error: tls: handshake failure",
                TransportFact(TransportReason.TLS_HANDSHAKE_FAILED),
            ),
            (
                certificate_prefix + "certificate signed by unknown authority",
                TransportFact(
                    TransportReason.TLS_CERTIFICATE, CertificateReason.UNKNOWN_AUTHORITY
                ),
            ),
            (
                certificate_prefix
                + "certificate has expired or is not yet valid: \u201c*.example.invalid\u201d certificate is expired",
                TransportFact(
                    TransportReason.TLS_CERTIFICATE, CertificateReason.LIFETIME
                ),
            ),
            (
                certificate_prefix
                + "certificate is valid for *.example.invalid, example.invalid, not wrong.host.example.invalid",
                TransportFact(
                    TransportReason.TLS_CERTIFICATE, CertificateReason.HOSTNAME
                ),
            ),
            ("EOF", TransportFact(TransportReason.CONNECTION_FAILED)),
            (
                'net/http: invalid header field value for "X-Ok"',
                CliFact(CliReason.INVALID_HEADER),
            ),
            (
                'unsupported protocol scheme "ftp"',
                CliFact(CliReason.UNSUPPORTED_SCHEME),
            ),
            ("stopped after 10 redirects", UNCLASSIFIED),
        ):
            with self.subTest(detail=detail):
                self.assert_fact(f'Get "{URL}": {detail}\n', fact)

    def test_native_cli_and_ambiguous_output_capture_table(self) -> None:
        for stderr, fact in (
            (
                "error connecting to nonexistent.invalid\ncheck your internet connection or https://githubstatus.com\n",
                TransportFact(TransportReason.DNS_LOOKUP_FAILED),
            ),
            ('net/http: invalid method "GET["\n', CliFact(CliReason.INVALID_REQUEST)),
            (
                "cannot iterate over: number (42)\n",
                CliFact(CliReason.OUTPUT_FILTER_FAILED),
            ),
            ("halt error: cannot iterate over: number (42)\n", UNCLASSIFIED),
            ("GraphQL: cannot iterate over: string\n", UNCLASSIFIED),
            ("gh: Something went wrong while executing your query\n", UNCLASSIFIED),
            (
                "gh: You have exceeded a secondary rate limit. (HTTP 403)\n",
                UNCLASSIFIED,
            ),
            ("gh: API rate limit exceeded for user ID 1. (HTTP 403)\n", UNCLASSIFIED),
            ("gh: Validation Failed (HTTP 422)\n", UNCLASSIFIED),
            ("gh: Resource not accessible by integration (HTTP 403)\n", UNCLASSIFIED),
        ):
            with self.subTest(stderr=stderr):
                self.assert_fact(stderr, fact)

    def test_connect_proxy_can_supply_the_certificate_reason_phrase(self) -> None:
        # gh api 2.103.3 after a loopback proxy rejects CONNECT with HTTP 403
        # and a reason phrase identical to a real certificate failure.
        stderr = b'Get "https://example.invalid/": tls: failed to verify certificate: x509: OSStatus -26276\n'
        args = ["api", "https://example.invalid/"]
        for variable in ("HTTPS_PROXY", "https_proxy"):
            with (
                self.subTest(variable=variable),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], 1, b"", stderr),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(args, env={variable: "http://127.0.0.1:8080"})
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))
            self.assertTrue(is_transient_gh_error(caught.exception))

    def test_decoder_error_does_not_establish_a_truncated_response(self) -> None:
        # gh api --jq emits this exact failure both for malformed JSON and
        # for the complete empty response to a conditional request.
        args = [*READ, "-H", 'If-None-Match: "fixture"']
        stderr = b"unexpected end of JSON input\n"
        for status in (304, 200):
            with (
                self.subTest(response_status=status),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], 1, b"", stderr),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(args, env={})
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))
            self.assertTrue(is_transient_gh_error(caught.exception))

    def test_invalid_hostname_usage_and_its_interrupted_prefix(self) -> None:
        # The terminal padding on the captured help has no semantic content.
        args = ["api", "user", "--hostname", "127.0.0.1:1"]
        fixture = (
            Path(__file__).with_name("fixtures") / "gh-api-invalid-hostname.stderr"
        )
        captured = fixture.read_bytes() + b"  \n"
        for result, expected in (
            (subprocess.CompletedProcess(["gh"], 1, b"", captured), Exited(1)),
            (
                subprocess.TimeoutExpired(
                    ["gh"], 0.25, stderr=captured.splitlines(keepends=True)[0]
                ),
                AttemptTimeout(250),
            ),
        ):
            with (
                self.subTest(outcome=expected),
                mock.patch("subprocess.run", side_effect=[result]),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(args, env={}, timeout=0.25)
            self.assertEqual(caught.exception.diagnostic.outcome, expected)
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))

    def assert_fact(self, stderr: str, fact: FailureFact) -> None:
        self.assertEqual(
            failure_facts(READ, stderr, 1, opaque_stderr=False, https_proxy=False),
            (fact,),
        )

    def test_error_round_trip_keeps_safe_diagnostic_and_retry(self) -> None:
        # A process boundary preserves either cooldown hint without exposing
        # the original buffers or letting framing promote the disposition.
        for framed, stdout, stderr, disposition in (
            (
                False,
                b"child-body-canary",
                b"gh: You have exceeded a secondary rate limit. (HTTP 403)\n",
                RetryDisposition.RATE_LIMIT,
            ),
            (
                True,
                (
                    b"HTTP/2.0 429\nContent-Type: application/json\r\n\r\n"
                    b'{"message":"You have exceeded a secondary rate limit."}'
                ),
                b"unexpected EOF\n",
                RetryDisposition.ORDINARY,
            ),
        ):
            with (
                self.subTest(framed=framed),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], 1, stdout, stderr),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(
                    READ[:2],
                    env={},
                    confirm_http_status=framed,
                    retry_from_http_status=not framed,
                )
            self.assertEqual(caught.exception.diagnostic.retry_disposition, disposition)
            self.assert_serialized_retry(caught.exception, stdout, stderr)

    def assert_serialized_retry(
        self, error: GhError, stdout: bytes, stderr: bytes
    ) -> None:
        serialized = pickle.dumps(error)
        restored = pickle.loads(serialized)
        assert isinstance(restored, GhError)
        self.assertEqual(restored.diagnostic, error.diagnostic)
        self.assertEqual(str(restored), str(error))
        self.assertEqual(restored.unsafe_child_output(), (b"", b""))
        self.assertNotIn(stdout, serialized)
        self.assertNotIn(stderr, serialized)

        def retry_once() -> str:
            if not waits:
                raise restored
            return "recovered"

        waits: list[float] = []
        self.assertEqual(
            retry_transient(
                retry_once,
                is_transient_gh_error,
                sleep=waits.append,
                on_retry=lambda _delay, _error: None,
            ),
            "recovered",
        )
        self.assertEqual(waits, [60])

    def test_raw_canaries_stay_private_on_failure_and_retry(self) -> None:
        # A POST runs once. The caller can log its diagnosis before read-back.
        # A timeout can retain a complete diagnostic and partial stdout.
        body, stderr = b"body-canary header-canary", TLS.encode()
        partial = stderr + b"stderr-canary"
        request = "argument-canary"
        argv = ["api", "-X", "POST", request]
        failed = subprocess.CompletedProcess(["gh"], 1, body, stderr)
        timed_out = subprocess.TimeoutExpired(argv, 0.25, output=body, stderr=stderr)
        interrupted = subprocess.TimeoutExpired(argv, 0.25, output=body, stderr=partial)
        launch = PermissionError(errno.EACCES, "cause-canary", "argument-canary")
        for result, outcome, raw in (
            (failed, Exited(1), (body, stderr)),
            (timed_out, AttemptTimeout(250), (body, stderr)),
            (interrupted, AttemptTimeout(250), (body, partial)),
            (
                launch,
                LaunchFailure(
                    LaunchProgram.GH, LaunchReason.PERMISSION_DENIED, errno.EACCES
                ),
                (b"", b""),
            ),
        ):
            logs = io.StringIO()
            with (
                self.subTest(outcome=outcome),
                mock.patch("subprocess.run", side_effect=[result]) as run,
                contextlib.redirect_stderr(logs),
            ):
                try:
                    run_gh(
                        argv, timeout=0.25, stdin=request, env={}, forward_stderr=True
                    )
                except GhError as error:
                    self.assertEqual(error.diagnostic.outcome, outcome)
                    self.assertEqual(error.unsafe_child_output(), raw)
                    self.assertIsNone(error.__context__)
                    if result is timed_out:
                        self.assertEqual(error.diagnostic.facts, (CERTIFICATE,))
                    if result is interrupted:
                        self.assertEqual(error.diagnostic.facts, (UNCLASSIFIED,))
                    trace = traceback.TracebackException.from_exception(
                        error, capture_locals=True
                    )
                    for frame in trace.stack:
                        if Path(frame.filename).parent.name == "gh_transient":
                            for canary in ("body", "header", "signed-url", "stderr"):
                                self.assertNotIn(f"{canary}-canary", repr(frame.locals))
                    logs.write(str(error) + repr(error) + traceback.format_exc())
                else:
                    self.fail("expected GhError")
            run.assert_called_once()
            self.assert_safe(logs.getvalue())

        logs = io.StringIO()
        done = subprocess.CompletedProcess(["gh"], 0, b"{}", b"")
        with (
            mock.patch("subprocess.run", side_effect=[failed, done]),
            contextlib.redirect_stderr(logs),
        ):
            self.assertEqual(
                read_gh(READ, sleep=lambda _: None, env={}, forward_stderr=True), "{}"
            )
        self.assertIn("tls certificate", logs.getvalue())
        self.assert_safe(logs.getvalue())

    def assert_safe(self, rendered: str) -> None:
        for canary in ("argument", "header", "body", "signed-url", "stderr", "cause"):
            self.assertNotIn(f"{canary}-canary", rendered)
