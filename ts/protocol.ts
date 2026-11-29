// Decode only the bundled helper's versioned control frames. The stdout
// stream is never parsed as a frame, even on failure.
import {
  decodeDiagnostic,
  integer,
  record,
  matchesMessage,
  type Diagnostic,
} from "./diagnostic";

const VERSION = 1;

export interface ChildOutput {
  readonly stdout: Buffer;
  readonly stderr: Buffer;
}

type Retry = Readonly<{ delaySeconds: number; message: string }>;
type Final =
  | Readonly<{ kind: "done" }>
  | Readonly<{ kind: "pages"; lengths: number[] }>
  | Readonly<{
      kind: "failure";
      message: string;
      diagnostic: Diagnostic;
      childOutput: ChildOutput;
    }>;

function bytes(input: unknown): Buffer | undefined {
  if (typeof input !== "string") return undefined;
  const decoded = Buffer.from(input, "base64");
  return decoded.toString("base64") === input ? decoded : undefined;
}

function hasPayload(
  frame: Record<string, unknown>,
  ...fields: string[]
): boolean {
  const keys = Object.keys(frame);
  return (
    keys.length === fields.length + 2 &&
    keys.every(
      (key) => key === "version" || key === "kind" || fields.includes(key),
    )
  );
}

export function decodeProtocol(
  stream: Buffer | undefined,
): { retries: Retry[]; final: Final } | undefined {
  const lines = stream?.toString("utf8").split("\n");
  // A truncated final write must never be accepted as a complete frame.
  if (lines?.pop() !== "") return undefined;
  const retries: Retry[] = [];
  let final: Final | undefined;
  for (const line of lines) {
    if (final !== undefined) return undefined;
    let event: unknown;
    try {
      event = JSON.parse(line);
    } catch {
      return undefined;
    }
    if (!record(event) || event["version"] !== VERSION) return undefined;
    const { kind, message, delaySeconds, diagnostic, stdout, stderr, lengths } =
      event;
    if (kind === "done") {
      if (!hasPayload(event)) return undefined;
      final = { kind };
      continue;
    }
    if (kind === "pages") {
      if (
        !hasPayload(event, "lengths") ||
        !Array.isArray(lengths) ||
        lengths.length === 0 ||
        !lengths.every((length: unknown) =>
          integer(length, 0, Number.MAX_SAFE_INTEGER),
        )
      )
        return undefined;
      final = { kind, lengths };
      continue;
    }
    const decoded = decodeDiagnostic(diagnostic);
    if (decoded === undefined || !matchesMessage(message, decoded))
      return undefined;
    if (kind === "retry") {
      if (
        !hasPayload(event, "delaySeconds", "message", "diagnostic") ||
        !integer(delaySeconds, 1, 2 ** 31 - 1) ||
        (decoded.retryDisposition !== "ordinary" &&
          decoded.retryDisposition !== "rate_limit")
      )
        return undefined;
      retries.push({ delaySeconds, message });
    } else if (kind === "failure") {
      if (!hasPayload(event, "message", "diagnostic", "stdout", "stderr"))
        return undefined;
      const output = bytes(stdout);
      const errors = bytes(stderr);
      if (output === undefined || errors === undefined) return undefined;
      final = {
        kind,
        message,
        diagnostic: decoded,
        childOutput: { stdout: output, stderr: errors },
      };
    } else {
      return undefined;
    }
  }
  return final === undefined ? undefined : { retries, final };
}
