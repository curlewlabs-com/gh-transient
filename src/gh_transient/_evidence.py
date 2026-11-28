"""Recognize non-status reasons in captured GitHub CLI failure shapes."""

from __future__ import annotations

import re

from gh_transient.classify import (
    GH_API_GRAPHQL_GAVE_UP,
    GH_CONNECT_FAILURE,
    GH_CUT_OFF_ANSWER,
    GH_GRAPHQL_GAVE_UP,
    GH_STATUS_SUFFIX,
    URL_ERROR,
)
from gh_transient.diagnostic import (
    AuthFact,
    AuthReason,
    CertificateReason,
    CliFact,
    CliReason,
    FailureFact,
    RateLimitFact,
    RateLimitScope,
    ResponseFact,
    ResponseReason,
    TransportFact,
    TransportReason,
)

# Complete gh preflight captures. Shell aliases can return the same code
# without producing any of these messages.
_AUTH_HELP = (
    (
        "To get started with GitHub CLI, please run:  gh auth login\n"
        "Alternatively, populate the GH_TOKEN environment variable "
        "with a GitHub API authentication token."
    ),
    "gh: To use GitHub CLI in automation, set the GH_TOKEN environment variable.",
    (
        "gh: To use GitHub CLI in a GitHub Actions workflow, "
        "set the GH_TOKEN environment variable. Example:\n"
        "  env:\n"
        "    GH_TOKEN: ${{ github.token }}"
    ),
)
_OS_STATUS = re.compile(r"x509: OSStatus (-?[0-9]{1,10})(?:$|[ :])")
_TRANSPORT = (
    (": connection refused", TransportReason.CONNECTION_REFUSED),
    (": connection reset by peer", TransportReason.CONNECTION_RESET),
    (": i/o timeout", TransportReason.NETWORK_TIMEOUT),
    (": operation timed out", TransportReason.NETWORK_TIMEOUT),
)
_REQUEST = (
    ("net/http: invalid header field ", CliReason.INVALID_HEADER),
    ("net/http: invalid ", CliReason.INVALID_REQUEST),
    ("unsupported protocol scheme ", CliReason.UNSUPPORTED_SCHEME),
)


def _url_fact(detail: str) -> FailureFact | None:
    for prefix, request_reason in _REQUEST:
        if detail.startswith(prefix):
            return CliFact(request_reason)
    cert = detail.removeprefix("tls: failed to verify certificate: ")
    if cert.startswith("x509: "):
        # gh api captured these subtypes against macOS platform trust and
        # expired, wrong-host and self-signed BadSSL fixtures.
        if (match := _OS_STATUS.match(cert)) is not None:
            code = int(match[1])
            if -(2**31) <= code < 2**31:
                return TransportFact(
                    TransportReason.TLS_CERTIFICATE,
                    CertificateReason.PLATFORM_TRUST,
                    code,
                )
        for prefix, certificate_reason in (
            (
                "x509: certificate signed by unknown authority",
                CertificateReason.UNKNOWN_AUTHORITY,
            ),
            (
                "x509: certificate has expired or is not yet valid",
                CertificateReason.LIFETIME,
            ),
            ("x509: certificate is valid for ", CertificateReason.HOSTNAME),
        ):
            if cert.startswith(prefix):
                return TransportFact(
                    TransportReason.TLS_CERTIFICATE, certificate_reason
                )
        return TransportFact(TransportReason.TLS_CERTIFICATE, CertificateReason.OTHER)
    if detail == "net/http: TLS handshake timeout":
        return TransportFact(TransportReason.TLS_HANDSHAKE_TIMEOUT)
    if detail == "remote error: tls: handshake failure":
        return TransportFact(TransportReason.TLS_HANDSHAKE_FAILED)
    for suffix, reason in _TRANSPORT:
        if detail.endswith(suffix):
            return TransportFact(reason)
    # HTTP redirect policy errors also use the Go wrapper after a response.
    return TransportFact(TransportReason.CONNECTION_FAILED) if detail == "EOF" else None


def _first_fact(line: str, emission: str) -> FailureFact | None:
    if (url := URL_ERROR.match(line)) is not None:
        return _url_fact(line[url.end() :])
    if line.startswith(GH_CONNECT_FAILURE):
        return TransportFact(TransportReason.DNS_LOOKUP_FAILED)
    if line == GH_CUT_OFF_ANSWER:
        return ResponseFact(ResponseReason.TRUNCATED)
    if line.startswith(GH_GRAPHQL_GAVE_UP) or (
        line.startswith(GH_API_GRAPHQL_GAVE_UP)
        and "\n" not in emission
        and GH_STATUS_SUFFIX.search(line) is None
    ):
        return ResponseFact(ResponseReason.GRAPHQL_RESOLVER_UNAVAILABLE)
    if line == "error parsing `--hostname`: invalid hostname" or line.startswith(
        "net/http: invalid method "
    ):
        return CliFact(CliReason.INVALID_REQUEST)
    if line.startswith("cannot iterate over: "):
        return CliFact(CliReason.OUTPUT_FILTER_FAILED)
    if line.startswith(("gh: ", "GraphQL: ")):
        message = line.removeprefix("gh: ").removeprefix("GraphQL: ")
        if message.startswith(
            ("API rate limit exceeded", "API rate limit already exceeded")
        ):
            return RateLimitFact(RateLimitScope.PRIMARY)
        if message.startswith("You have exceeded a secondary rate limit"):
            return RateLimitFact(RateLimitScope.SECONDARY)
        if line == "gh: Bad credentials (HTTP 401)":
            return AuthFact(AuthReason.API_CREDENTIALS_REJECTED)
        if message.startswith(
            (
                "Resource not accessible by integration",
                "Resource not accessible by personal access token",
            )
        ):
            return AuthFact(AuthReason.TOKEN_PERMISSION_DENIED)
        if message == "Validation Failed (HTTP 422)":
            return CliFact(CliReason.VALIDATION_FAILED)
    return None


def failure_facts(
    stderr: str, exit_code: int | None, *, api_trace: bool
) -> tuple[FailureFact, ...]:
    emission = stderr.rstrip("\n")
    if not api_trace:
        if exit_code == 4 and emission in _AUTH_HELP:
            return (AuthFact(AuthReason.CLI_CREDENTIALS_MISSING),)
        # A later line might be a continuation of response text or a jq
        # error value, even when it has the shape of a distinct CLI failure.
        fact = _first_fact(emission.partition("\n")[0], emission)
        if fact is not None:
            return (fact,)
    return (CliFact(CliReason.UNCLASSIFIED),)
