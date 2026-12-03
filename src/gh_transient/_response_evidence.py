"""Derive quota, authentication and GraphQL facts from a framed API error."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Never, cast
from urllib.parse import urlsplit

from gh_transient._api_response import ResponseFrame, response_headers
from gh_transient.diagnostic import (
    AuthFact,
    AuthReason,
    GraphQLErrorFact,
    GraphQLErrorType,
    RateLimitFact,
    RateLimitScope,
)

_HEADER_NAMES = {
    b"content-type",
    b"x-ratelimit-remaining",
    b"x-ratelimit-reset",
    b"x-ratelimit-resource",
}
# The leading statements name the failure. Support guidance and request IDs
# after them vary, including in the captures in cli/cli#10426 and hub4j/github-api#2009.
_PRIMARY = re.compile(r"API rate limit (?:already )?exceeded\b")
_SECONDARY = re.compile(r"You have exceeded a secondary rate limit\b")
_PERMISSION = re.compile(
    r"Resource not accessible by (?:integration|personal access token)\b"
)
_RATE_LIMIT_PAGES = {
    "rest/overview/rate-limits-for-the-rest-api",
    "rest/using-the-rest-api/rate-limits-for-the-rest-api",
}
_RATE_LIMIT_SECTIONS = {
    "about-primary-rate-limits": RateLimitScope.PRIMARY,
    "about-secondary-rate-limits": RateLimitScope.SECONDARY,
}
_QUOTA_STATUS = {403, 429}
type _Fact = AuthFact | RateLimitFact


@dataclass(frozen=True, slots=True)
class _GraphQLError:
    error_type: GraphQLErrorType
    quota_scope: RateLimitScope | None


def _headers(stdout: bytes, frame: ResponseFrame) -> dict[bytes, bytes]:
    # gh joins repeated HTTP values with a comma. None of these fields can
    # supply evidence from a list, even if one element has a recognized value.
    return {
        name: values[0]
        for name, values in response_headers(stdout, frame, _HEADER_NAMES).items()
        if len(values) == 1 and b"," not in values[0]
    }


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("repeated JSON key")
    return result


def _invalid_constant(_value: str) -> Never:
    raise ValueError("non-JSON constant")


def _envelope(body: bytes) -> dict[str, object]:
    try:
        decoded: object = json.loads(
            body, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError):
        return {}
    return cast("dict[str, object]", decoded) if isinstance(decoded, dict) else {}


def _message_scope(message: object) -> RateLimitScope:
    if isinstance(message, str):
        if _SECONDARY.match(message):
            return RateLimitScope.SECONDARY
        if _PRIMARY.match(message):
            return RateLimitScope.PRIMARY
    return RateLimitScope.UNKNOWN


def _documentation_scope(value: object) -> RateLimitScope:
    if (
        not isinstance(value, str)
        or not value.startswith("https://docs.github.com/")
        or any(not "!" <= char <= "~" for char in value)
    ):
        return RateLimitScope.UNKNOWN
    url = urlsplit(value)
    path = url.path.removeprefix("/").removeprefix("en/")
    # Older captured responses use this version prefix and resources page.
    path = path.removeprefix("free-pro-team@latest/")
    if (
        path == "rest/overview/resources-in-the-rest-api"
        and url.fragment == "secondary-rate-limits"
    ):
        return RateLimitScope.SECONDARY
    if path in _RATE_LIMIT_PAGES:
        return _RATE_LIMIT_SECTIONS.get(url.fragment, RateLimitScope.UNKNOWN)
    return RateLimitScope.UNKNOWN


def _error_facts(
    envelope: dict[str, object],
    errors: tuple[_GraphQLError, ...],
    *,
    status: int,
    graphql: bool,
    primary_exhausted: bool,
) -> tuple[_Fact, ...]:
    facts: list[_Fact] = []
    message = envelope.get("message")
    root_scope = RateLimitScope.UNKNOWN
    if status in _QUOTA_STATUS:
        scope = _message_scope(message)
        documented = _documentation_scope(envelope.get("documentation_url"))
        root_scope = scope if scope is not RateLimitScope.UNKNOWN else documented
        permission = (
            status == 403
            and isinstance(message, str)
            and _PERMISSION.match(message) is not None
        )
        if documented is not RateLimitScope.UNKNOWN and (
            permission
            or (scope is not RateLimitScope.UNKNOWN and scope is not documented)
        ):
            facts.append(RateLimitFact(RateLimitScope.UNKNOWN))
        elif (
            scope is RateLimitScope.SECONDARY or documented is RateLimitScope.SECONDARY
        ):
            facts.append(RateLimitFact(RateLimitScope.SECONDARY))
        elif scope is RateLimitScope.PRIMARY and primary_exhausted:
            facts.append(RateLimitFact(scope))
        elif permission:
            facts.append(AuthFact(AuthReason.TOKEN_PERMISSION_DENIED))
    if status == 401 and message == "Bad credentials":
        facts.append(AuthFact(AuthReason.API_CREDENTIALS_REJECTED))
    graphql_facts: list[RateLimitFact] = []
    graphql_claims: set[RateLimitScope] = set()
    if status in (200, 403, 429):
        for error in errors:
            claim = error.quota_scope
            if claim is None:
                continue
            graphql_claims.add(claim)
            if claim is RateLimitScope.PRIMARY and not primary_exhausted:
                claim = RateLimitScope.UNKNOWN
            graphql_facts.append(RateLimitFact(claim))
    # Typed errors can contradict a root claim even when they cannot be
    # attributed to a GraphQL request. Positive attribution is separate.
    if graphql_facts:
        if facts and isinstance(facts[0], AuthFact):
            return ()
        root_claims = facts
        if not root_claims and root_scope is not RateLimitScope.UNKNOWN:
            # A primary claim can contradict typed quota before proving exhaustion.
            root_claims = [RateLimitFact(root_scope)]
        if root_claims and any(
            scope is not RateLimitScope.UNKNOWN
            and RateLimitFact(scope) not in root_claims
            for scope in graphql_claims
        ):
            return (RateLimitFact(RateLimitScope.UNKNOWN),)
    if graphql:
        facts.extend(graphql_facts)
    return tuple(dict.fromkeys(facts))


def _graphql_errors(envelope: dict[str, object]) -> tuple[_GraphQLError, ...]:
    errors = envelope.get("errors")
    if not isinstance(errors, list):
        return ()
    decoded: list[_GraphQLError] = []
    for error in cast("list[object]", errors):
        if not isinstance(error, dict):
            continue
        fields = cast("dict[str, object]", error)
        name = fields.get("type")
        if not isinstance(name, str):
            continue
        try:
            error_type = GraphQLErrorType(name)
        except ValueError:
            # Unknown values cannot supply text to a log-safe diagnostic.
            continue
        scope = (
            _message_scope(fields.get("message"))
            if error_type is GraphQLErrorType.RATE_LIMITED
            else None
        )
        decoded.append(_GraphQLError(error_type, scope))
    return tuple(decoded)


def response_facts(
    stdout: bytes, frame: ResponseFrame, *, projected: bool, graphql: bool
) -> tuple[_Fact | GraphQLErrorFact, ...]:
    facts: tuple[_Fact | GraphQLErrorFact, ...] = ()
    if not projected:
        headers = _headers(stdout, frame)
        media_type = headers.get(b"content-type", b"").partition(b";")[0].lower()
        if media_type == b"application/json" or (
            media_type.startswith(b"application/") and media_type.endswith(b"+json")
        ):
            remaining = headers.get(b"x-ratelimit-remaining")
            reset = headers.get(b"x-ratelimit-reset", b"")
            envelope = _envelope(stdout[frame.body_offset :])
            errors = _graphql_errors(envelope)
            is_graphql = graphql or headers.get(b"x-ratelimit-resource") == b"graphql"
            facts = _error_facts(
                envelope,
                errors,
                status=frame.status,
                graphql=is_graphql,
                primary_exhausted=remaining == b"0" and reset.isdigit(),
            )
            if is_graphql:
                facts += tuple(
                    GraphQLErrorFact(name)
                    for name in sorted({error.error_type for error in errors})
                )
    if frame.status == 429 and not any(
        isinstance(fact, RateLimitFact) for fact in facts
    ):
        return (*facts, RateLimitFact(RateLimitScope.UNKNOWN))
    return facts
