"""Paired API responses exercise attribution through the actual retry boundary."""

from __future__ import annotations

import json
import subprocess
import unittest
from collections.abc import Sequence
from itertools import product
from unittest.mock import Mock, patch

from gh_transient import (
    GhError,
    RetryDisposition,
    is_transient_gh_error,
    read_gh,
    read_gh_pages,
    retry_transient,
    run_gh,
    run_gh_bytes,
)
from gh_transient.diagnostic import (
    AuthFact,
    AuthReason,
    GraphQLErrorFact,
    GraphQLErrorType,
    RateLimitFact,
    RateLimitScope,
)

REST = ["api", "example"]
GRAPHQL = ["api", "graphql", "--input", "-"]
FLAGS_FIRST = ["api", "--input", "-", "graphql"]
PRIMARY = "API rate limit exceeded for user ID 1."
SECONDARY = "You have exceeded a secondary rate limit."
SECONDARY_WITH_SUPPORT = (
    SECONDARY + " Please wait a few minutes before you try again. If you reach out to "
    "GitHub Support for help, please include the request ID AAAA:BBBB:CCCC:DDDD."
)
RATE_LIMIT_DOC = (
    "https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api"
)
SECONDARY_DOC = RATE_LIMIT_DOC + "#about-secondary-rate-limits"
EXHAUSTED = b"X-RateLimit-Remaining: 0\r\nX-RateLimit-Reset: 1780000000\r\n"
GRAPHQL_RESOURCE = b"X-RateLimit-Resource: graphql\r\n"


def reply(
    status: int,
    body: object,
    headers: bytes = b"",
    stderr: bytes = b"",
) -> subprocess.CompletedProcess[bytes]:
    # gh prints LF after the status line and CRLF after its header lines.
    return subprocess.CompletedProcess(
        ["gh"],
        int(status != 200 or (isinstance(body, dict) and "errors" in body)),
        f"HTTP/2.0 {status}\nContent-Type: application/json\r\n".encode()
        + headers
        + b"\r\n"
        + json.dumps(body, separators=(",", ":")).encode()
        + b"\n",
        stderr,
    )


def framed_mutation() -> str:
    return run_gh(
        GRAPHQL,
        env={},
        confirm_http_status=True,
        retry_from_http_status=False,
    )


class TestResponseEvidence(unittest.TestCase):
    def failure(
        self, args: Sequence[str], response: subprocess.CompletedProcess[bytes]
    ) -> GhError:
        with (
            patch("subprocess.run", return_value=response),
            self.assertRaises(GhError) as caught,
        ):
            run_gh(args, env={}, confirm_http_status=True)
        return caught.exception

    def test_graphql_error_names_are_log_safe_evidence(self) -> None:
        # A missing issue arrived as a failed gh exit on a complete HTTP 200 frame.
        private = "PRIVATE_ERROR_DETAILS"
        response = reply(
            200,
            {
                "errors": [
                    {"type": "NOT_FOUND", "message": private},
                    {"type": "FORBIDDEN", "message": private},
                    {"type": private, "message": private},
                    {"type": "NOT_FOUND", "message": private},
                ]
            },
        )
        error = self.failure(GRAPHQL, response)
        self.assertEqual(
            tuple(
                fact
                for fact in error.diagnostic.facts
                if isinstance(fact, GraphQLErrorFact)
            ),
            (
                GraphQLErrorFact(GraphQLErrorType.FORBIDDEN),
                GraphQLErrorFact(GraphQLErrorType.NOT_FOUND),
            ),
        )
        self.assertIn("graphql: NOT_FOUND", str(error))
        self.assertNotIn(private, str(error))
        self.assertEqual(error.diagnostic.retry_disposition, RetryDisposition.TERMINAL)

        for args in (REST, [*GRAPHQL, "--jq", "."]):
            with self.subTest(args=args):
                error = self.failure(args, response)
                self.assertNotIn("graphql:", str(error))

    def test_identical_403_stdout_can_be_a_projection_or_a_response(self) -> None:
        # Real gh 2.103.3 printed these same bytes both for the unmodified
        # server error and for a generic 403 transformed by jq.
        response = reply(
            403,
            {"message": SECONDARY},
            b"X-RateLimit-Remaining: 5\r\n",
            b"gh: HTTP 403\n",
        )
        for flag in ("--jq", "-q", "--template", "-t"):
            with self.subTest(flag=flag):
                error = self.failure([*REST, flag, "projection"], response)
                self.assertEqual(error.diagnostic.confirmed_http_status, 403)
                self.assertNotIn(
                    RateLimitFact(RateLimitScope.SECONDARY), error.diagnostic.facts
                )
                self.assertEqual(
                    error.diagnostic.retry_disposition, RetryDisposition.TERMINAL
                )

        error = self.failure(
            REST,
            subprocess.CompletedProcess(
                response.args,
                1,
                response.stdout,
                b"gh: " + SECONDARY.encode() + b" (HTTP 403)\n",
            ),
        )
        self.assertIn(RateLimitFact(RateLimitScope.SECONDARY), error.diagnostic.facts)
        self.assertEqual(
            error.diagnostic.retry_disposition, RetryDisposition.RATE_LIMIT
        )

    def test_rest_primary_needs_the_error_and_unambiguous_exhaustion(self) -> None:
        # The REST response in cli/cli#10426 includes the support suffix.
        with_support = (
            "API rate limit exceeded for installation ID 42. If you reach out "
            "to GitHub Support for help, please include the request ID "
            "AAAA:BBBB:CCCC:DDDD:EEEE and timestamp 2025-02-12 18:18:31 UTC."
        )
        for body, headers, primary in (
            ({"message": PRIMARY}, EXHAUSTED, True),
            ({"message": with_support}, EXHAUSTED, True),
            ({"message": PRIMARY + " Wait for the counter to reset."}, EXHAUSTED, True),
            ({"message": PRIMARY}, b"X-RateLimit-Remaining: 0\r\n", False),
            ({"message": PRIMARY}, EXHAUSTED + b"x-ratelimit-remaining: 6\r\n", False),
            ({"message": PRIMARY}, EXHAUSTED.replace(b"0\r\n", b"0, 0\r\n", 1), False),
            ({"message": "Forbidden"}, EXHAUSTED, False),
            ({"data": {"message": PRIMARY}}, EXHAUSTED, False),
            ({"message": "text contains " + PRIMARY}, EXHAUSTED, False),
        ):
            with self.subTest(body=body, headers=headers):
                error = self.failure(REST, reply(403, body, headers))
                self.assertEqual(
                    RateLimitFact(RateLimitScope.PRIMARY) in error.diagnostic.facts,
                    primary,
                )
                self.assertEqual(
                    error.diagnostic.retry_disposition, RetryDisposition.TERMINAL
                )

    def test_graphql_scope_is_per_typed_error(self) -> None:
        body = {
            "errors": [
                {"type": "RATE_LIMITED", "message": PRIMARY},
                {"type": "RATE_LIMITED", "message": SECONDARY},
                {"type": "RATE_LIMITED", "message": "quota"},
                {"type": "NOT_FOUND", "message": SECONDARY},
            ]
        }
        error = self.failure(GRAPHQL, reply(200, body, EXHAUSTED))
        self.assertEqual(error.diagnostic.confirmed_http_status, 200)
        self.assertEqual(
            {
                fact.scope
                for fact in error.diagnostic.facts
                if isinstance(fact, RateLimitFact)
            },
            {RateLimitScope.PRIMARY, RateLimitScope.SECONDARY, RateLimitScope.UNKNOWN},
        )

        unrelated = {"errors": [{"type": "NOT_FOUND", "message": SECONDARY}]}
        for args, candidate in (
            (GRAPHQL, unrelated),
            (REST, body),
            ([*GRAPHQL, "-q", "."], body),
        ):
            with self.subTest(args=args, body=candidate):
                error = self.failure(args, reply(200, candidate, EXHAUSTED))
                self.assertFalse(
                    any(
                        isinstance(fact, RateLimitFact)
                        for fact in error.diagnostic.facts
                    )
                )

        # A published installation response had a positive remaining counter
        # alongside RATE_LIMITED (release-drafter/release-drafter#1018).
        error = self.failure(
            GRAPHQL,
            reply(
                200,
                {"errors": [{"type": "RATE_LIMITED", "message": PRIMARY}]},
                EXHAUSTED.replace(b": 0\r\n", b": 4\r\n"),
            ),
        )
        self.assertIn(RateLimitFact(RateLimitScope.UNKNOWN), error.diagnostic.facts)
        self.assertNotIn(RateLimitFact(RateLimitScope.PRIMARY), error.diagnostic.facts)

    def test_authentication_and_permissions_are_independent_of_quota(self) -> None:
        denied = {"message": "Resource not accessible by integration"}
        requirements = b"X-Accepted-GitHub-Permissions: contents=read\r\n"
        for args, status, body, headers, reason in (
            (
                REST,
                401,
                {"message": "Bad credentials"},
                b"",
                AuthReason.API_CREDENTIALS_REJECTED,
            ),
            (
                REST,
                403,
                denied,
                EXHAUSTED + requirements,
                AuthReason.TOKEN_PERMISSION_DENIED,
            ),
            (
                REST,
                403,
                {
                    "message": "Resource not accessible by personal access token. "
                    + SECONDARY
                },
                EXHAUSTED + requirements,
                AuthReason.TOKEN_PERMISSION_DENIED,
            ),
            (REST, 403, {"message": "Forbidden"}, requirements, None),
            (REST, 403, {"message": "Bad credentials"}, b"", None),
            (REST, 404, denied, requirements, None),
            ([*REST, "--jq", "."], 403, denied, requirements, None),
        ):
            with self.subTest(args=args, status=status, body=body):
                error = self.failure(args, reply(status, body, headers))
                self.assertEqual(
                    tuple(
                        fact.reason
                        for fact in error.diagnostic.facts
                        if isinstance(fact, AuthFact)
                    ),
                    () if reason is None else (reason,),
                )
                self.assertFalse(
                    any(
                        isinstance(fact, RateLimitFact)
                        for fact in error.diagnostic.facts
                    )
                )

    def test_403_conflicts_are_checked_even_without_graphql_identity(self) -> None:
        cases = (
            (SECONDARY, (RateLimitFact(RateLimitScope.UNKNOWN),)),
            ("Resource not accessible by integration", ()),
        )
        for (message, facts), args, resource in product(
            cases, (GRAPHQL, FLAGS_FIRST), (b"", GRAPHQL_RESOURCE)
        ):
            with self.subTest(message=message, args=args, resource=resource):
                error = self.failure(
                    args,
                    reply(
                        403,
                        {
                            "message": message,
                            "errors": [{"type": "RATE_LIMITED", "message": PRIMARY}],
                        },
                        EXHAUSTED + resource,
                    ),
                )
                self.assertEqual(error.diagnostic.confirmed_http_status, 403)
                self.assertEqual(
                    error.diagnostic.retry_disposition, RetryDisposition.TERMINAL
                )
                self.assertEqual(
                    tuple(
                        fact
                        for fact in error.diagnostic.facts
                        if isinstance(fact, AuthFact | RateLimitFact)
                    ),
                    facts,
                )

    def test_graphql_resource_header_identifies_a_flags_first_request(self) -> None:
        envelope = {"errors": [{"type": "RATE_LIMITED", "message": SECONDARY}]}
        error = self.failure(FLAGS_FIRST, reply(200, envelope, GRAPHQL_RESOURCE))
        self.assertIn(RateLimitFact(RateLimitScope.SECONDARY), error.diagnostic.facts)
        error = self.failure(FLAGS_FIRST, reply(200, envelope))
        self.assertFalse(
            any(isinstance(fact, RateLimitFact) for fact in error.diagnostic.facts)
        )
        projected = self.failure(
            ["api", "-q{message: .quoted}", "graphql"],
            reply(403, {"message": SECONDARY}),
        )
        self.assertEqual(projected.diagnostic.confirmed_http_status, 403)
        self.assertEqual(
            projected.diagnostic.retry_disposition, RetryDisposition.TERMINAL
        )

    def test_truncated_or_ambiguous_envelopes_keep_only_status(self) -> None:
        response = reply(403, {})
        for body in (
            b'{"message":',
            b'{"message":"You have exceeded a secondary rate limit."} junk',
            b'{"message":"Forbidden","message":"You have exceeded a secondary rate limit."}',
        ):
            with self.subTest(body=body):
                response.stdout = (
                    response.stdout.split(b"\r\n\r\n")[0] + b"\r\n\r\n" + body
                )
                error = self.failure(REST, response)
                self.assertEqual(error.diagnostic.confirmed_http_status, 403)
                self.assertEqual(
                    error.diagnostic.retry_disposition, RetryDisposition.TERMINAL
                )

    def test_confirmed_secondary_403_and_any_429_use_the_cooldown(self) -> None:
        success = reply(200, {"value": 1})
        for status, body, headers, scope in (
            (403, {"message": SECONDARY}, b"", RateLimitScope.SECONDARY),
            (403, {"message": SECONDARY_WITH_SUPPORT}, b"", RateLimitScope.SECONDARY),
            # These complete messages are captured in octokit/plugin-throttling.js#566
            # and googleapis/release-please#1503.
            (
                403,
                {
                    "message": SECONDARY
                    + " Please wait a few minutes before you try again."
                },
                b"",
                RateLimitScope.SECONDARY,
            ),
            (
                403,
                {
                    "message": "You have exceeded a secondary rate limit and have been temporarily blocked from content creation. Please retry your request again later."
                },
                b"",
                RateLimitScope.SECONDARY,
            ),
            (429, {"message": SECONDARY}, EXHAUSTED, RateLimitScope.SECONDARY),
            (429, {"message": PRIMARY}, EXHAUSTED, RateLimitScope.PRIMARY),
            (429, {"message": "Too Many Requests"}, EXHAUSTED, RateLimitScope.UNKNOWN),
        ):
            waits: list[float] = []
            with (
                self.subTest(status=status, scope=scope),
                patch(
                    "subprocess.run",
                    side_effect=[reply(status, body, headers), success],
                ),
            ):
                self.assertEqual(
                    read_gh(REST, env={}, confirm_http_status=True, sleep=waits.append),
                    success.stdout.split(b"\r\n\r\n")[1].decode(),
                )
            self.assertEqual(waits, [60])
            self.assertIn(
                RateLimitFact(scope),
                self.failure(REST, reply(status, body, headers)).diagnostic.facts,
            )

    def test_framed_mutation_keeps_transport_retry_and_secondary_cooldown(self) -> None:
        # A mutator can collect the HTTP facts without borrowing the read
        # policy that treats a status as conclusive after a short transfer.
        success = reply(200, {"data": {"mutation": True}})
        typed_limit = {"errors": [{"type": "RATE_LIMITED", "message": SECONDARY}]}
        statuses: list[int | None] = []

        def capture_status(_delay: float, error: Exception) -> None:
            assert isinstance(error, GhError)
            statuses.append(error.diagnostic.confirmed_http_status)

        for response, status, delay in (
            (reply(403, {}, stderr=b"unexpected EOF\n"), 403, 5),
            (reply(429, {}, stderr=b"gh: HTTP 429\n"), 429, 5),
            (reply(429, {"message": SECONDARY}, stderr=b"gh: HTTP 429\n"), 429, 60),
            (reply(200, typed_limit, stderr=b"unexpected EOF\n"), 200, 60),
        ):
            waits: list[float] = []
            statuses.clear()

            with (
                self.subTest(status=status, delay=delay),
                patch("subprocess.run", side_effect=[response, success]),
            ):
                retry_transient(
                    framed_mutation,
                    is_transient_gh_error,
                    sleep=waits.append,
                    on_retry=capture_status,
                )
            self.assertEqual(waits, [delay])
            self.assertEqual(statuses, [status])

    def test_framed_mutation_retry_requires_a_cli_failure_hint(self) -> None:
        # A GraphQL field error can arrive alongside an applied write. A
        # server error can also look retryable only to the framed read policy.
        error_body = {
            "data": {"mutation": {"id": "applied"}},
            "errors": [{"type": "RATE_LIMITED", "message": SECONDARY}],
        }
        for response, status in (
            (reply(200, error_body), 200),
            (reply(503, {}, stderr=b"gh: temporarily unavailable\n"), 503),
        ):
            waits: list[float] = []
            with (
                self.subTest(status=status),
                patch("subprocess.run", return_value=response) as run,
                self.assertRaises(GhError) as caught,
            ):
                retry_transient(
                    framed_mutation, is_transient_gh_error, sleep=waits.append
                )
            self.assertEqual(waits, [])
            run.assert_called_once()
            self.assertEqual(caught.exception.diagnostic.confirmed_http_status, status)
            if status == 200:
                self.assertIn(
                    RateLimitFact(RateLimitScope.SECONDARY),
                    caught.exception.diagnostic.facts,
                )

    def test_framed_secondary_wait_respects_deadline_before_shared_budget(self) -> None:
        # The transport's short rung fits here, but the framed wait does not.
        typed_limit = {"errors": [{"type": "RATE_LIMITED", "message": SECONDARY}]}
        secondary = reply(200, typed_limit, stderr=b"unexpected EOF\n")
        waits: list[float] = []
        charge = Mock(return_value=True)
        failures: list[GhError] = []

        def attempt() -> bytes:
            try:
                return run_gh_bytes(
                    GRAPHQL,
                    env={},
                    confirm_http_status=True,
                    retry_from_http_status=False,
                )
            except GhError as error:
                failures.append(error)
                raise

        with (
            patch("subprocess.run", return_value=secondary) as run,
            self.assertRaises(GhError) as caught,
        ):
            retry_transient(
                attempt,
                is_transient_gh_error,
                sleep=waits.append,
                may_retry=charge,
                deadline=130.0,
                clock=lambda: 100.0,
            )
        self.assertIs(caught.exception, failures[0])
        self.assertEqual(caught.exception.diagnostic.confirmed_http_status, 200)
        self.assertEqual(waits, [])
        charge.assert_not_called()
        run.assert_called_once()

    def test_framed_secondary_limit_spends_only_the_existing_ordinary_rungs(
        self,
    ) -> None:
        # Framed evidence must neither skip the remaining ordinary rungs nor
        # admit another attempt from the separate cooldown budget.
        ordinary = reply(500, {}, stderr=b"gh: HTTP 500\n")
        secondary = reply(429, {"message": SECONDARY}, stderr=b"unexpected EOF\n")
        for replies, delays in (
            ([secondary] * 4, [60, 60, 60]),
            ([ordinary] * 3 + [secondary], [5, 20, 60]),
        ):
            for separate in (False, True):
                waits: list[float] = []
                with (
                    self.subTest(delays=delays, separate=separate),
                    patch("subprocess.run", side_effect=replies) as run,
                    self.assertRaises(GhError) as caught,
                ):
                    retry_transient(
                        framed_mutation,
                        is_transient_gh_error,
                        separate_rate_limit_cooldown=separate,
                        sleep=waits.append,
                        on_retry=lambda _delay, _error: None,
                    )
                self.assertEqual(waits, delays)
                self.assertEqual(run.call_count, 4)
                self.assertIs(
                    caught.exception.diagnostic.retry_disposition,
                    RetryDisposition.ORDINARY,
                )

    def test_suffixed_403_retries_when_reading_pages(self) -> None:
        # The support suffix is present in a captured GitHub 403 in hub4j/github-api#2009.
        url = "https://api.github.com/repos/owner/repo/actions/runs"
        success = reply(200, {"workflow_runs": []})
        waits: list[float] = []
        with patch(
            "subprocess.run",
            side_effect=[reply(403, {"message": SECONDARY_WITH_SUPPORT}), success],
        ):
            pages = read_gh_pages(url, env={}, sleep=waits.append)
        self.assertEqual(pages, (success.stdout.split(b"\r\n\r\n")[1],))
        self.assertEqual(waits, [60])

    def test_specific_documentation_targets_supply_scope(self) -> None:
        old_doc = "https://docs.github.com/en/free-pro-team@latest/rest/overview/resources-in-the-rest-api#secondary-rate-limits"
        versioned_doc = SECONDARY_DOC.replace("#", "?apiVersion=2022-11-28#")
        spoof_doc = SECONDARY_DOC.replace("docs.github.com", "docs.github.com.invalid")
        unrelated_doc = "https://docs.github.com/other#about-secondary-rate-limits"
        nested = {"documentation_url": SECONDARY_DOC, "message": SECONDARY}
        for body, secondary in (
            ({"documentation_url": old_doc}, True),
            ({"documentation_url": versioned_doc}, True),
            ({"documentation_url": RATE_LIMIT_DOC}, False),
            (
                {"documentation_url": RATE_LIMIT_DOC + "#about-primary-rate-limits"},
                False,
            ),
            (
                {"documentation_url": RATE_LIMIT_DOC + "#exceeding-the-rate-limit"},
                False,
            ),
            ({"documentation_url": spoof_doc}, False),
            ({"documentation_url": unrelated_doc}, False),
            ({"data": nested}, False),
            ({"message": "The test expected: " + SECONDARY}, False),
            ({"message": "You have exceeded a secondary rate limiter setting."}, False),
        ):
            with self.subTest(body=body):
                error = self.failure(REST, reply(403, body))
                self.assertEqual(
                    error.diagnostic.retry_disposition,
                    RetryDisposition.RATE_LIMIT
                    if secondary
                    else RetryDisposition.TERMINAL,
                )

    def test_conflicting_documentation_and_message_give_unknown_quota(self) -> None:
        for status, message, documentation in (
            (403, PRIMARY, SECONDARY_DOC),
            (403, SECONDARY, RATE_LIMIT_DOC + "#about-primary-rate-limits"),
            (403, "Resource not accessible by integration.", SECONDARY_DOC),
            (429, PRIMARY, SECONDARY_DOC),
        ):
            with self.subTest(status=status, message=message):
                body = {"message": message, "documentation_url": documentation}
                error = self.failure(REST, reply(status, body, EXHAUSTED))
                self.assertEqual(
                    tuple(
                        fact
                        for fact in error.diagnostic.facts
                        if isinstance(fact, AuthFact | RateLimitFact)
                    ),
                    (RateLimitFact(RateLimitScope.UNKNOWN),),
                )
                self.assertEqual(
                    error.diagnostic.retry_disposition,
                    RetryDisposition.RATE_LIMIT
                    if status == 429
                    else RetryDisposition.TERMINAL,
                )

    def test_projection_spellings_withhold_body_evidence_even_for_empty_values(
        self,
    ) -> None:
        response = reply(
            403, {"message": SECONDARY_WITH_SUPPORT, "documentation_url": SECONDARY_DOC}
        )
        for flags in (
            ["--jq="],
            ["-q="],
            ["-t="],
            ["-q", ""],
            ["--template="],
            ["--silent=false"],
            ["-Hq=fixture"],
        ):
            with self.subTest(flags=flags):
                error = self.failure([*REST, *flags], response)
                self.assertEqual(
                    error.diagnostic.retry_disposition,
                    RetryDisposition.TERMINAL,
                )
                self.assertEqual(error.diagnostic.confirmed_http_status, 403)
                self.assertNotIn(
                    RateLimitFact(RateLimitScope.SECONDARY), error.diagnostic.facts
                )

    def test_primary_claim_conflicts_with_secondary_without_exhaustion(self) -> None:
        # Missing exhaustion headers cannot make an opposing primary claim disappear.
        primary_doc = RATE_LIMIT_DOC + "#about-primary-rate-limits"
        claims = (
            ({"documentation_url": primary_doc}, SECONDARY_WITH_SUPPORT),
            ({"message": PRIMARY}, SECONDARY_WITH_SUPPORT),
            ({"message": SECONDARY_WITH_SUPPORT}, PRIMARY),
        )
        statuses = (
            (403, RetryDisposition.TERMINAL),
            (429, RetryDisposition.RATE_LIMIT),
        )
        for (root, typed), (status, disposition) in product(claims, statuses):
            body = {**root, "errors": [{"type": "RATE_LIMITED", "message": typed}]}
            with self.subTest(status=status, body=body):
                error = self.failure(GRAPHQL, reply(status, body))
                self.assertEqual(
                    tuple(
                        fact
                        for fact in error.diagnostic.facts
                        if isinstance(fact, AuthFact | RateLimitFact)
                    ),
                    (RateLimitFact(RateLimitScope.UNKNOWN),),
                )
                self.assertEqual(error.diagnostic.retry_disposition, disposition)

    def test_graphql_quota_compares_all_known_scopes(self) -> None:
        for root, messages, expected, scopes in (
            (
                PRIMARY,
                (PRIMARY, SECONDARY),
                RetryDisposition.TERMINAL,
                {RateLimitScope.UNKNOWN},
            ),
            (
                SECONDARY,
                ("quota",),
                RetryDisposition.RATE_LIMIT,
                {RateLimitScope.SECONDARY, RateLimitScope.UNKNOWN},
            ),
        ):
            with self.subTest(root=root):
                error = self.failure(
                    GRAPHQL,
                    reply(
                        403,
                        {
                            "message": root,
                            "errors": [
                                {"type": "RATE_LIMITED", "message": message}
                                for message in messages
                            ],
                        },
                        EXHAUSTED,
                    ),
                )
                self.assertEqual(error.diagnostic.retry_disposition, expected)
                self.assertEqual(
                    {
                        fact.scope
                        for fact in error.diagnostic.facts
                        if isinstance(fact, RateLimitFact)
                    },
                    scopes,
                )
