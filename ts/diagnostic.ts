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
const RESPONSE = [
  "truncated",
  "graphql_resolver_unavailable",
  "other",
] as const;
const CLI = [
  "cancelled",
  "invalid_request",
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
  | Readonly<{ kind: "response"; reason: (typeof RESPONSE)[number] }>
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
  const { kind, status, scope, reason, certificateReason, osStatus } = input;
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

// Python owns the rendering. Restrict its display channel to the fixed
// vocabulary independently of the presence of a well-formed diagnostic.
function words(values: readonly string[]): string {
  return values.map((value) => value.replaceAll("_", " ")).join("|");
}

const outcomeText = new RegExp(
  `^(?:gh exited -?\\d{1,10}|gh timed out after \\d{1,16}ms|gh read deadline exhausted|gh outcome unclassified|could not start (?:gh|other|process): (?:${words(LAUNCH)})(?: \\(errno -?\\d{1,10}\\))?)$`,
);
const factText = new RegExp(
  `^(?:HTTP [1-5]\\d{2}|(?:${words(SCOPES)}) rate limit|auth: (?:${words(AUTH)})|transport: (?:${words(TRANSPORT)})(?: \\((?:${words(CERTIFICATES)})\\))?(?: OSStatus -?\\d{1,10})?|response: (?:${words(RESPONSE)})|cli: (?:${words(CLI)})|unclassified)$`,
);
const retryText = new Set(RETRY.map((value) => `retry: ${value}`));

export function safeMessage(input: unknown): input is string {
  if (typeof input !== "string" || /[\r\n\u2028\u2029]/u.test(input))
    return false;
  const pieces = input.split(" | ");
  const outcome = pieces.shift();
  const retry = pieces.pop();
  if (
    outcome === undefined ||
    !outcomeText.test(outcome) ||
    retry === undefined ||
    !retryText.has(retry)
  ) {
    return false;
  }
  const amount = /(?:exited |after |errno )(-?\d+)/u.exec(outcome)?.[1];
  if (
    amount !== undefined &&
    !(outcome.startsWith("gh timed out")
      ? integer(Number(amount), 0, Number.MAX_SAFE_INTEGER)
      : int32(Number(amount)))
  ) {
    return false;
  }
  return pieces.every((piece) => {
    const osStatus = / OSStatus (-?\d+)/u.exec(piece)?.[1];
    return (
      factText.test(piece) &&
      (osStatus === undefined || int32(Number(osStatus)))
    );
  });
}
