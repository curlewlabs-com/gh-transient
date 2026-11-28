"""Failure evidence and its raw-output boundary at the Python entry points."""

from __future__ import annotations

import contextlib
import errno
import io
import subprocess
import traceback
import unittest
from unittest import mock

from gh_transient import GhError, read_gh, run_gh
from gh_transient._evidence import failure_facts
from gh_transient.diagnostic import (
    AttemptTimeout,
    AuthFact,
    AuthReason,
    CertificateReason,
    CliFact,
    CliReason,
    Exited,
    LaunchFailure,
    LaunchProgram,
    LaunchReason,
    RateLimitFact,
    RateLimitScope,
    ResponseFact,
    ResponseReason,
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
        for stdout, stderr in (
            (b'{"message":"Not Found"}', not_found),
            (b'{"errors":"Not Found (HTTP 404)"}', not_found),
            (
                b"",
                b"error: jq data error\nHTTP 404: Not Found (https://example.invalid/path)\n",
            ),
        ):
            with (
                self.subTest(stdout=stdout),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(["gh"], 1, stdout, stderr),
                ) as run,
                self.assertRaises(GhError) as caught,
            ):
                read_gh(READ)
            self.assertEqual(caught.exception.diagnostic.outcome, Exited(1))
            self.assertEqual(caught.exception.diagnostic.facts, (UNCLASSIFIED,))
            self.assertEqual(caught.exception.unsafe_child_output(), (stdout, stderr))
            self.assertEqual(run.call_args.args[0], ["gh", *READ])

    def test_trace_precedence_suppresses_stderr_evidence(self) -> None:
        for env, expected in (
            ({"GH_DEBUG": "verbose,api"}, UNCLASSIFIED),
            ({"DEBUG": "api"}, UNCLASSIFIED),
            ({"GH_DEBUG": "", "DEBUG": "api"}, CERTIFICATE),
        ):
            with (
                self.subTest(env=env),
                mock.patch(
                    "subprocess.run",
                    return_value=subprocess.CompletedProcess(
                        ["gh"], 1, b"", TLS.encode()
                    ),
                ),
                self.assertRaises(GhError) as caught,
            ):
                run_gh(READ, env=env)
            self.assertEqual(caught.exception.diagnostic.facts, (expected,))

    def test_typed_transport_auth_and_response_shapes(self) -> None:
        for stderr, code, fact in (
            (TLS, 1, CERTIFICATE),
            ('Get "/": stopped after 10 redirects', 1, UNCLASSIFIED),
            (
                f'Get "{URL}": dial tcp 192.0.2.1:443: connect: connection refused',
                1,
                TransportFact(TransportReason.CONNECTION_REFUSED),
            ),
            (
                "error connecting to nonexistent.invalid\ncheck your internet connection or https://githubstatus.com\n",
                1,
                TransportFact(TransportReason.DNS_LOOKUP_FAILED),
            ),
            (
                "gh: Bad credentials (HTTP 401)\n",
                1,
                AuthFact(AuthReason.API_CREDENTIALS_REJECTED),
            ),
            (
                "gh: To use GitHub CLI in automation, set the GH_TOKEN environment variable.\n",
                4,
                AuthFact(AuthReason.CLI_CREDENTIALS_MISSING),
            ),
            (
                "gh: To use GitHub CLI in a GitHub Actions workflow, set the GH_TOKEN environment variable. Example:",
                4,
                UNCLASSIFIED,
            ),
            (
                "gh: You have exceeded a secondary rate limit. (HTTP 403)",
                1,
                RateLimitFact(RateLimitScope.SECONDARY),
            ),
            (
                "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
                1,
                RateLimitFact(RateLimitScope.PRIMARY),
            ),
            ("GraphQL: cannot iterate over: string", 1, UNCLASSIFIED),
            ("unexpected end of JSON input", 1, ResponseFact(ResponseReason.TRUNCATED)),
            (
                "gh: Something went wrong while executing your query",
                1,
                ResponseFact(ResponseReason.GRAPHQL_RESOLVER_UNAVAILABLE),
            ),
        ):
            with self.subTest(stderr=stderr, code=code):
                self.assertEqual(failure_facts(stderr, code, api_trace=False), (fact,))

    def test_raw_canaries_stay_private_on_failure_and_retry(self) -> None:
        # A POST runs once. The same diagnosis can be logged before a caller
        # separately reads back its effect. A timeout retains complete facts
        # and partial bytes while discarding the raw Python exception chain.
        body, stderr = b"body-canary header-canary", TLS.encode() + b"stderr-canary"
        argv = ["api", "-X", "POST", "argument-canary"]
        failed = subprocess.CompletedProcess(["gh"], 1, body, stderr)
        timed_out = subprocess.TimeoutExpired(argv, 0.25, output=body, stderr=stderr)
        launch = PermissionError(errno.EACCES, "cause-canary", "argument-canary")
        for result, outcome, raw in (
            (failed, Exited(1), (body, stderr)),
            (timed_out, AttemptTimeout(250), (body, stderr)),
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
                    run_gh(argv, timeout=0.25, stdin=body.decode(), forward_stderr=True)
                except GhError as error:
                    self.assertEqual(error.diagnostic.outcome, outcome)
                    self.assertEqual(error.unsafe_child_output(), raw)
                    self.assertIsNone(error.__context__)
                    if result is timed_out:
                        self.assertEqual(error.diagnostic.facts, (CERTIFICATE,))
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
                read_gh(READ, sleep=lambda _: None, forward_stderr=True), "{}"
            )
        self.assertIn("tls certificate", logs.getvalue())
        self.assert_safe(logs.getvalue())

    def assert_safe(self, rendered: str) -> None:
        for canary in ("argument", "header", "body", "signed-url", "stderr", "cause"):
            self.assertNotIn(f"{canary}-canary", rendered)
