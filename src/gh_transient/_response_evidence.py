"""Derive quota and authentication facts from a framed API error."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Never, cast

from gh_transient._api_response import ResponseFrame
from gh_transient.diagnostic import AuthFact, AuthReason, RateLimitFact, RateLimitScope

_HEADER_NAMES = {
    b"content-type",
    b"x-ratelimit-remaining",
    b"x-ratelimit-reset",
    b"x-ratelimit-resource",
}
# GitHub's user and installation variants can append a support request ID and
# timestamp. Keep the whole message anchored so unrelated errors cannot name it.
_PRIMARY = re.compile(
    r"API rate limit (?:already )?exceeded(?: for (?:user|installation) ID [0-9]+)?\.?"
    r"(?: If you reach out to GitHub Support for help, please include the request ID"
    r" [A-F0-9:]+(?: and timestamp [0-9-]+ [0-9:]+ UTC)?\.)?"
)
_SECONDARY = {
    "You have exceeded a secondary rate limit.",
    "You have exceeded a secondary rate limit. Please wait a few minutes before you try again.",
    "You have exceeded a secondary rate limit and have been temporarily blocked from content creation. Please retry your request again later.",
}
_PERMISSION = {
    "Resource not accessible by integration",
    "Resource not accessible by personal access token",
}
_QUOTA_STATUS = {403, 429}
type _Fact = AuthFact | RateLimitFact


def _headers(stdout: bytes, frame: ResponseFrame) -> dict[bytes, bytes]:
    values: dict[bytes, bytes] = {}
    occurrences: Counter[bytes] = Counter()
    for line in stdout[frame.headers_offset : frame.body_offset].split(b"\r\n"):
        name, _, value = line.partition(b":")
        name = name.lower()
        if name in _HEADER_NAMES:
            occurrences[name] += 1
            values[name] = value.strip(b" \t")
    # gh joins repeated HTTP values with a comma. None of these fields can
    # supply evidence from a list, even if one element has a recognized value.
    return {
        name: value
        for name, value in values.items()
        if occurrences[name] == 1 and b"," not in value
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


def _scope(message: object, *, primary_exhausted: bool) -> RateLimitScope:
    if isinstance(message, str):
        if message in _SECONDARY:
            return RateLimitScope.SECONDARY
        if primary_exhausted and _PRIMARY.fullmatch(message):
            return RateLimitScope.PRIMARY
    return RateLimitScope.UNKNOWN


def _error_facts(
    envelope: dict[str, object],
    *,
    status: int,
    graphql: bool,
    primary_exhausted: bool,
) -> tuple[_Fact, ...]:
    facts: list[_Fact] = []
    message = envelope.get("message")
    if status in _QUOTA_STATUS:
        scope = _scope(message, primary_exhausted=primary_exhausted)
        if scope is not RateLimitScope.UNKNOWN:
            facts.append(RateLimitFact(scope))
        if status == 403 and isinstance(message, str) and message in _PERMISSION:
            facts.append(AuthFact(AuthReason.TOKEN_PERMISSION_DENIED))
    if status == 401 and message == "Bad credentials":
        facts.append(AuthFact(AuthReason.API_CREDENTIALS_REJECTED))
    graphql_facts: list[RateLimitFact] = []
    if status in (200, 403, 429):
        errors = envelope.get("errors")
        if isinstance(errors, list):
            for error in cast("list[object]", errors):
                if not isinstance(error, dict):
                    continue
                fields = cast("dict[str, object]", error)
                if fields.get("type") == "RATE_LIMITED":
                    scope = _scope(
                        fields.get("message"), primary_exhausted=primary_exhausted
                    )
                    graphql_facts.append(RateLimitFact(scope))
    # Typed errors can contradict a root claim even when they cannot be
    # attributed to a GraphQL request. Positive attribution is separate.
    if facts and graphql_facts:
        known = {
            fact for fact in graphql_facts if fact.scope is not RateLimitScope.UNKNOWN
        }
        if isinstance(facts[0], AuthFact):
            return ()
        if known.difference(facts):
            return (RateLimitFact(RateLimitScope.UNKNOWN),)
    if graphql:
        facts.extend(graphql_facts)
    return tuple(dict.fromkeys(facts))


def response_facts(
    stdout: bytes, frame: ResponseFrame, *, projected: bool, graphql: bool
) -> tuple[_Fact, ...]:
    facts: tuple[_Fact, ...] = ()
    if not projected:
        headers = _headers(stdout, frame)
        media_type = headers.get(b"content-type", b"").partition(b";")[0].lower()
        if media_type == b"application/json" or (
            media_type.startswith(b"application/") and media_type.endswith(b"+json")
        ):
            remaining = headers.get(b"x-ratelimit-remaining")
            reset = headers.get(b"x-ratelimit-reset", b"")
            facts = _error_facts(
                _envelope(stdout[frame.body_offset :]),
                status=frame.status,
                graphql=graphql or headers.get(b"x-ratelimit-resource") == b"graphql",
                primary_exhausted=remaining == b"0" and reset.isdigit(),
            )
    if frame.status == 429 and not any(
        isinstance(fact, RateLimitFact) for fact in facts
    ):
        return (*facts, RateLimitFact(RateLimitScope.UNKNOWN))
    return facts
