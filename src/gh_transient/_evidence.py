"""Recognize non-status reasons in captured GitHub CLI failure shapes."""

from __future__ import annotations

import re
from collections.abc import Sequence

from gh_transient.classify import (
    GH_CONNECT_FAILURE,
    URL_ERROR,
)
from gh_transient.diagnostic import (
    AuthFact,
    AuthReason,
    CertificateReason,
    CliFact,
    CliReason,
    FailureFact,
    TransportFact,
    TransportReason,
)

# gh rejects aliases and extension names that collide with built-in commands.
# Restrict evidence to the native leaves whose stderr producers are known.
_NATIVE_COMMANDS = {
    ("run", "list"),
    ("run", "view"),
    ("issue", "list"),
    ("issue", "create"),
    ("issue", "comment"),
    ("issue", "edit"),
    ("issue", "close"),
    ("label", "create"),
    ("pr", "comment"),
}
_DNS_ADVICE = "check your internet connection or https://githubstatus.com"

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
        if detail.startswith(
            ("dial tcp ", "read tcp ", "write tcp ", "proxyconnect tcp:")
        ) and detail.endswith(suffix):
            return TransportFact(reason)
    # HTTP redirect policy errors also use the Go wrapper after a response.
    return TransportFact(TransportReason.CONNECTION_FAILED) if detail == "EOF" else None


def _native_fact(emission: str, *, https_proxy: bool) -> FailureFact | None:
    line, separator, rest = emission.partition("\n")
    if line.startswith(GH_CONNECT_FAILURE) and rest == _DNS_ADVICE:
        return TransportFact(TransportReason.DNS_LOOKUP_FAILED)
    if separator:
        return None
    if (url := URL_ERROR.match(line)) is not None:
        # Go forwards a rejecting CONNECT proxy's reason phrase through the
        # same URL wrapper. Proxy routing is not visible in the failure.
        return None if https_proxy else _url_fact(line[url.end() :])
    if line.startswith("net/http: invalid method "):
        return CliFact(CliReason.INVALID_REQUEST)
    if line.startswith("cannot iterate over: "):
        return CliFact(CliReason.OUTPUT_FILTER_FAILED)
    return None


def failure_facts(
    args: Sequence[str],
    stderr: str,
    exit_code: int | None,
    *,
    opaque_stderr: bool,
    https_proxy: bool,
) -> tuple[FailureFact, ...]:
    # The frame must be complete. A timeout can cut off apparent continuation
    # lines, and aliases, traces and terminal pagers can share the same stream.
    native = bool(args) and (args[0] == "api" or tuple(args[:2]) in _NATIVE_COMMANDS)
    # Explicit browser and editor modes can relay a helper's stderr.
    delegated = (
        bool(args)
        and args[0] != "api"
        and any(
            arg.partition("=")[0] in ("--web", "--editor")
            or arg.startswith(("-w", "-e"))
            for arg in args[2:]
        )
    )
    if native and not delegated and not opaque_stderr and stderr.endswith("\n"):
        emission = stderr.removesuffix("\n")
        if exit_code == 4 and emission in _AUTH_HELP:
            return (AuthFact(AuthReason.CLI_CREDENTIALS_MISSING),)
        # gh: and GraphQL: can prefix response text verbatim. jq prefixes
        # caller-controlled text with error: or halt error:.
        if (fact := _native_fact(emission, https_proxy=https_proxy)) is not None:
            return (fact,)
    return (CliFact(CliReason.UNCLASSIFIED),)
