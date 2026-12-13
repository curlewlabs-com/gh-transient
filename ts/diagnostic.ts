// The immutable public diagnostic and validation of its Python wire fields.
const RETRY = ["terminal", "ordinary", "rate_limit", "other"] as const;
const SCOPES = ["primary", "secondary", "unknown"] as const;
const AUTH = [
  "cli_credentials_missing",
  "api_credentials_rejected",
  "token_permission_denied",
  "other",
] as const;
const TRANSPORT = [
  "tls_certificate",
  "tls_handshake_timeout",
  "tls_handshake_failed",
  "dns_lookup_failed",
  "connection_refused",
  "connection_reset",
  "network_timeout",
  "connection_failed",
  "other",
] as const;
const CERTIFICATES = [
  "unknown_authority",
  "hostname",
  "lifetime",
  "platform_trust",
  "other",
] as const;
// Never emitted by any release; the next minor release removes these reasons
// and the "response" fact. No captured response attributes a truncation or a
// GraphQL resolver failure (issues #55 and #57).
const RESPONSE = [
  "truncated",
  "graphql_resolver_unavailable",
  "other",
] as const;
const GRAPHQL_ERROR_TYPES = ["NOT_FOUND", "FORBIDDEN", "RATE_LIMITED"] as const;
const CLI = [
  "cancelled",
  "invalid_request",
  "invalid_pagination_link",
  "invalid_timeout",
  "invalid_header",
  "unsupported_scheme",
  "output_filter_failed",
  "validation_failed",
  "unclassified",
] as const;
const LAUNCH = ["missing", "permission_denied", "other"] as const;

export type RetryDisposition = (typeof RETRY)[number];
export type LaunchReason = (typeof LAUNCH)[number];
export type GraphQLErrorType = (typeof GRAPHQL_ERROR_TYPES)[number];
export type BridgeReason =
  "unexpected_exit" | "terminated" | "invalid_envelope" | "other";

export type FailureFact =
  | Readonly<{ kind: "http"; status: number }>
  | Readonly<{ kind: "rate_limit"; scope: (typeof SCOPES)[number] }>
  | Readonly<{ kind: "auth"; reason: (typeof AUTH)[number] }>
  | Readonly<{
      kind: "transport";
      reason: (typeof TRANSPORT)[number];
      certificateReason: (typeof CERTIFICATES)[number] | null;
      osStatus: number | null;
    }>
  /** Never emitted by any release; removed in the next minor release. */
  | Readonly<{ kind: "response"; reason: (typeof RESPONSE)[number] }>
  | Readonly<{ kind: "graphql_error"; errorType: GraphQLErrorType }>
  | Readonly<{ kind: "cli"; reason: (typeof CLI)[number] }>;

export type AttemptOutcome =
  | Readonly<{ kind: "exited"; exitCode: number }>
  | Readonly<{ kind: "timeout"; limitMs: number }>
  | Readonly<{ kind: "deadline_exhausted" }>
  | Readonly<{ kind: "other" }>
  | Readonly<{
      kind: "launch";
      program: "gh" | "python3" | "other";
      reason: LaunchReason;
      errno: number | null;
    }>
  | Readonly<{
      kind: "bridge_failed";
      reason: BridgeReason;
      helperStatus?: number;
      signal?: NodeJS.Signals;
    }>;

export interface Diagnostic {
  readonly outcome: AttemptOutcome;
  readonly facts: readonly FailureFact[];
  readonly retryDisposition: RetryDisposition;
}

export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function oneOf<const T extends string>(
  values: readonly T[],
  value: unknown,
): value is T {
  return (
    typeof value === "string" && values.some((candidate) => candidate === value)
  );
}

export function integer(
  value: unknown,
  min: number,
  max: number,
): value is number {
  return (
    typeof value === "number" &&
    Number.isSafeInteger(value) &&
    value >= min &&
    value <= max
  );
}

export function int32(value: unknown): value is number {
  return integer(value, -(2 ** 31), 2 ** 31 - 1);
}

function decodeOutcome(input: unknown): AttemptOutcome | undefined {
  if (!record(input)) return undefined;
  const { kind, exitCode, limitMs, program, reason, errno } = input;
  switch (kind) {
    case "exited":
      if (int32(exitCode)) return Object.freeze({ kind, exitCode });
      break;
    case "timeout":
      if (integer(limitMs, 0, Number.MAX_SAFE_INTEGER))
        return Object.freeze({ kind, limitMs });
      break;
    case "deadline_exhausted":
    case "other":
      return Object.freeze({ kind });
    case "launch":
      if (
        oneOf(["gh", "other"], program) &&
        oneOf(LAUNCH, reason) &&
        (errno === null || int32(errno))
      ) {
        return Object.freeze({ kind, program, reason, errno });
      }
  }
  return undefined;
}

function decodeFact(input: unknown): FailureFact | undefined {
  if (!record(input)) return undefined;
  const {
    kind,
    status,
    scope,
    reason,
    certificateReason,
    osStatus,
    errorType,
  } = input;
  switch (kind) {
    case "http":
      if (integer(status, 100, 599)) return Object.freeze({ kind, status });
      break;
    case "rate_limit":
      if (oneOf(SCOPES, scope)) return Object.freeze({ kind, scope });
      break;
    case "auth":
      if (oneOf(AUTH, reason)) return Object.freeze({ kind, reason });
      break;
    case "transport":
      if (
        oneOf(TRANSPORT, reason) &&
        (certificateReason === null ||
          oneOf(CERTIFICATES, certificateReason)) &&
        (osStatus === null || int32(osStatus))
      ) {
        return Object.freeze({ kind, reason, certificateReason, osStatus });
      }
      break;
    case "response":
      if (oneOf(RESPONSE, reason)) return Object.freeze({ kind, reason });
      break;
    case "graphql_error":
      if (oneOf(GRAPHQL_ERROR_TYPES, errorType))
        return Object.freeze({ kind, errorType });
      break;
    case "cli":
      if (oneOf(CLI, reason)) return Object.freeze({ kind, reason });
  }
  return undefined;
}

export function decodeDiagnostic(input: unknown): Diagnostic | undefined {
  if (!record(input)) return undefined;
  const { facts, retryDisposition } = input;
  const outcome = decodeOutcome(input["outcome"]);
  if (
    outcome === undefined ||
    !Array.isArray(facts) ||
    !oneOf(RETRY, retryDisposition)
  ) {
    return undefined;
  }
  const decoded: FailureFact[] = [];
  for (const item of facts as unknown[]) {
    const fact = decodeFact(item);
    if (fact === undefined) return undefined;
    decoded.push(fact);
  }
  return Object.freeze({
    outcome,
    facts: Object.freeze(decoded),
    retryDisposition,
  });
}

// Check the Python display text against the version's fixed rendering
// grammar and the decoded fields. Only Python's string is displayed.
function words(value: string): string {
  return value.replaceAll("_", " ");
}

function outcomeText(outcome: AttemptOutcome): string | undefined {
  switch (outcome.kind) {
    case "exited":
      return `gh exited ${outcome.exitCode}`;
    case "timeout":
      return `gh timed out after ${outcome.limitMs}ms`;
    case "deadline_exhausted":
      return "gh read deadline exhausted";
    case "other":
      return "gh outcome unclassified";
    case "launch":
      return (
        `could not start ${outcome.program}: ${words(outcome.reason)}` +
        (outcome.errno === null ? "" : ` (errno ${outcome.errno})`)
      );
    case "bridge_failed":
      return undefined;
  }
}

function factText(fact: FailureFact): string {
  switch (fact.kind) {
    case "http":
      return `HTTP ${fact.status}`;
    case "rate_limit":
      return `${fact.scope} rate limit`;
    case "auth":
    case "cli":
    case "response":
      return `${fact.kind}: ${words(fact.reason)}`;
    case "graphql_error":
      return `graphql: ${fact.errorType}`;
    case "transport":
      return (
        `transport: ${words(fact.reason)}` +
        (fact.certificateReason === null
          ? ""
          : ` (${words(fact.certificateReason)})`) +
        (fact.osStatus === null ? "" : ` OSStatus ${fact.osStatus}`)
      );
  }
}

export function matchesMessage(
  input: unknown,
  diagnostic: Diagnostic,
): input is string {
  const outcome = outcomeText(diagnostic.outcome);
  return (
    outcome !== undefined &&
    input ===
      [
        outcome,
        ...diagnostic.facts.map(factText).sort(),
        `retry: ${diagnostic.retryDisposition}`,
      ].join(" | ")
  );
}
