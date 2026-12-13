"""The closed evidence and log-safe rendering of a failed gh attempt."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal


class RetryDisposition(StrEnum):
    TERMINAL = "terminal"
    ORDINARY = "ordinary"
    RATE_LIMIT = "rate_limit"
    OTHER = "other"


class RateLimitScope(StrEnum):
    PRIMARY = "primary"
    SECONDARY = "secondary"
    UNKNOWN = "unknown"


class AuthReason(StrEnum):
    CLI_CREDENTIALS_MISSING = "cli_credentials_missing"
    API_CREDENTIALS_REJECTED = "api_credentials_rejected"
    TOKEN_PERMISSION_DENIED = "token_permission_denied"
    OTHER = "other"


class TransportReason(StrEnum):
    TLS_CERTIFICATE = "tls_certificate"
    TLS_HANDSHAKE_TIMEOUT = "tls_handshake_timeout"
    TLS_HANDSHAKE_FAILED = "tls_handshake_failed"
    DNS_LOOKUP_FAILED = "dns_lookup_failed"
    CONNECTION_REFUSED = "connection_refused"
    CONNECTION_RESET = "connection_reset"
    NETWORK_TIMEOUT = "network_timeout"
    CONNECTION_FAILED = "connection_failed"
    OTHER = "other"


class CertificateReason(StrEnum):
    UNKNOWN_AUTHORITY = "unknown_authority"
    HOSTNAME = "hostname"
    LIFETIME = "lifetime"
    PLATFORM_TRUST = "platform_trust"
    OTHER = "other"


class ResponseReason(StrEnum):
    """Never produced by gh-transient; the next minor release removes it.

    No captured response attributes a truncation or a GraphQL resolver failure,
    so the package builds no ResponseFact; only a caller-built diagnostic can.
    """

    TRUNCATED = "truncated"
    GRAPHQL_RESOLVER_UNAVAILABLE = "graphql_resolver_unavailable"
    OTHER = "other"


class GraphQLErrorType(StrEnum):
    NOT_FOUND = "NOT_FOUND"
    FORBIDDEN = "FORBIDDEN"
    RATE_LIMITED = "RATE_LIMITED"


class CliReason(StrEnum):
    CANCELLED = "cancelled"
    INVALID_REQUEST = "invalid_request"
    INVALID_PAGINATION_LINK = "invalid_pagination_link"
    INVALID_TIMEOUT = "invalid_timeout"
    INVALID_HEADER = "invalid_header"
    UNSUPPORTED_SCHEME = "unsupported_scheme"
    OUTPUT_FILTER_FAILED = "output_filter_failed"
    VALIDATION_FAILED = "validation_failed"
    UNCLASSIFIED = "unclassified"


@dataclass(frozen=True, slots=True)
class HttpFact:
    status: int
    kind: Literal["http"] = field(default="http", init=False)


@dataclass(frozen=True, slots=True)
class RateLimitFact:
    scope: RateLimitScope
    kind: Literal["rate_limit"] = field(default="rate_limit", init=False)


@dataclass(frozen=True, slots=True)
class AuthFact:
    reason: AuthReason
    kind: Literal["auth"] = field(default="auth", init=False)


@dataclass(frozen=True, slots=True)
class TransportFact:
    reason: TransportReason
    certificate_reason: CertificateReason | None = None
    os_status: int | None = None
    kind: Literal["transport"] = field(default="transport", init=False)


@dataclass(frozen=True, slots=True)
class ResponseFact:
    """Never produced by gh-transient; the next minor release removes it.

    See ResponseReason for why the package builds none.
    """

    reason: ResponseReason
    kind: Literal["response"] = field(default="response", init=False)


@dataclass(frozen=True, slots=True)
class GraphQLErrorFact:
    error_type: GraphQLErrorType
    kind: Literal["graphql_error"] = field(default="graphql_error", init=False)


@dataclass(frozen=True, slots=True)
class CliFact:
    reason: CliReason
    kind: Literal["cli"] = field(default="cli", init=False)


type FailureFact = (
    HttpFact
    | RateLimitFact
    | AuthFact
    | TransportFact
    | ResponseFact
    | GraphQLErrorFact
    | CliFact
)


class LaunchProgram(StrEnum):
    GH = "gh"
    OTHER = "other"


class LaunchReason(StrEnum):
    MISSING = "missing"
    PERMISSION_DENIED = "permission_denied"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class LaunchFailure:
    program: LaunchProgram
    reason: LaunchReason
    errno: int | None = None
    kind: Literal["launch"] = field(default="launch", init=False)


@dataclass(frozen=True, slots=True)
class AttemptTimeout:
    limit_ms: int
    kind: Literal["timeout"] = field(default="timeout", init=False)


@dataclass(frozen=True, slots=True)
class DeadlineExhausted:
    kind: Literal["deadline_exhausted"] = field(
        default="deadline_exhausted", init=False
    )


@dataclass(frozen=True, slots=True)
class Exited:
    exit_code: int
    kind: Literal["exited"] = field(default="exited", init=False)


@dataclass(frozen=True, slots=True)
class OtherOutcome:
    kind: Literal["other"] = field(default="other", init=False)


type AttemptOutcome = (
    LaunchFailure | AttemptTimeout | DeadlineExhausted | Exited | OtherOutcome
)


@dataclass(frozen=True, slots=True)
class Diagnostic:
    outcome: AttemptOutcome
    facts: tuple[FailureFact, ...]
    retry_disposition: RetryDisposition

    @property
    def confirmed_http_status(self) -> int | None:
        """Return the status when attributable HTTP observations agree."""
        statuses = {
            fact.status
            for fact in self.facts
            if isinstance(fact, HttpFact)
            and type(fact.status) is int
            and 100 <= fact.status <= 599
        }
        return next(iter(statuses)) if len(statuses) == 1 else None


def _number(value: int, minimum: int = -(2**31), maximum: int = 2**31 - 1) -> str:
    return (
        str(value) if type(value) is int and minimum <= value <= maximum else "unknown"
    )


def _matches_enum(value: object, enum_type: type[StrEnum]) -> bool:
    # Python annotations do not validate values passed to public constructors.
    return isinstance(value, enum_type)


def _outcome_message(outcome: AttemptOutcome) -> str:
    match outcome:
        case Exited(exit_code=code):
            return f"gh exited {_number(code)}"
        case AttemptTimeout(limit_ms=limit_ms):
            return f"gh timed out after {_number(limit_ms, 0, 2**53 - 1)}ms"
        case DeadlineExhausted():
            return "gh read deadline exhausted"
        case LaunchFailure(program=program, reason=reason, errno=errno):
            name = program.value if _matches_enum(program, LaunchProgram) else "process"
            why = reason.value if _matches_enum(reason, LaunchReason) else "other"
            errno_text = "" if errno is None else f" (errno {_number(errno)})"
            return f"could not start {name}: {why.replace('_', ' ')}{errno_text}"
        case _:
            return "gh outcome unclassified"


def _fact_message(fact: FailureFact) -> str:
    match fact:
        case HttpFact(status=status):
            return f"HTTP {_number(status, 100, 599)}"
        case RateLimitFact(scope=scope) if _matches_enum(scope, RateLimitScope):
            return f"{scope.value} rate limit"
        case AuthFact(reason=reason) if _matches_enum(reason, AuthReason):
            return f"auth: {reason.value.replace('_', ' ')}"
        case TransportFact(
            reason=reason, certificate_reason=certificate, os_status=code
        ) if _matches_enum(reason, TransportReason):
            detail = reason.value.replace("_", " ")
            if isinstance(certificate, CertificateReason):
                detail += f" ({certificate.value.replace('_', ' ')})"
            if code is not None:
                detail += f" OSStatus {_number(code)}"
            return f"transport: {detail}"
        case ResponseFact(reason=reason) if _matches_enum(reason, ResponseReason):
            return f"response: {reason.value.replace('_', ' ')}"
        case GraphQLErrorFact(error_type=error_type) if _matches_enum(
            error_type, GraphQLErrorType
        ):
            return f"graphql: {error_type.value}"
        case CliFact(reason=reason) if _matches_enum(reason, CliReason):
            return f"cli: {reason.value.replace('_', ' ')}"
        case _:
            return "unclassified"


def render_diagnostic(diagnostic: Diagnostic) -> str:
    facts = sorted(_fact_message(fact) for fact in diagnostic.facts)
    disposition = diagnostic.retry_disposition
    retry = (
        disposition.value if _matches_enum(disposition, RetryDisposition) else "other"
    )
    return " | ".join(
        [
            _outcome_message(diagnostic.outcome),
            *facts,
            f"retry: {retry}",
        ]
    )
