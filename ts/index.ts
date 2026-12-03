// Run a read through the Python classifier and retry ladder in this tarball.
import { spawnSync } from "node:child_process";
import { constants } from "node:os";
import { fileURLToPath } from "node:url";

import {
  int32,
  type AttemptOutcome,
  type Diagnostic,
  type LaunchReason,
} from "./diagnostic";
import { decodeProtocol, type ChildOutput } from "./protocol";

export type {
  AttemptOutcome,
  BridgeReason,
  Diagnostic,
  FailureFact,
  GraphQLErrorType,
  LaunchReason,
  RetryDisposition,
} from "./diagnostic";
export type { ChildOutput } from "./protocol";

const PACKAGE_PYTHON = fileURLToPath(new URL("../src", import.meta.url));
// -I keeps the caller's cwd, PYTHONPATH, and user site-packages out of the
// import path. -S keeps site startup from writing before the bridge owns
// the streams. Add only the copy of Python source shipped with this launcher.
const LAUNCH =
  "import sys; sys.path.insert(0, sys.argv.pop(1)); " +
  "from gh_transient._bridge import main; sys.exit(main())";
const INTERNAL = Symbol("GhReadError constructor");

export interface ReadGhOptions {
  // A file holding the retries left to every call that names it.
  readonly budgetFile?: string;
  readonly confirmHttpStatus?: boolean;
}

export interface ReadGhPagesOptions {
  readonly budgetFile?: string;
  readonly jq?: string;
}

export class GhReadError extends Error {
  override name = "GhReadError";
  readonly diagnostic: Diagnostic;
  readonly #childOutput: ChildOutput | undefined;

  constructor(
    token: typeof INTERNAL,
    diagnostic: Diagnostic,
    message: string,
    childOutput?: ChildOutput,
  ) {
    if (token !== INTERNAL)
      throw new TypeError("GhReadError is raised by gh-transient");
    super(message);
    this.diagnostic = diagnostic;
    this.#childOutput = childOutput;
    Object.freeze(this);
  }

  /** Raw child bytes may contain credentials and signed URLs. Never log them. */
  unsafeChildOutput(): ChildOutput {
    return {
      stdout: Buffer.from(this.#childOutput?.stdout ?? []),
      stderr: Buffer.from(this.#childOutput?.stderr ?? []),
    };
  }
}

function helperFailure(outcome: AttemptOutcome, detail: string): GhReadError {
  return new GhReadError(
    INTERNAL,
    Object.freeze({
      outcome: Object.freeze(outcome),
      facts: Object.freeze([]),
      retryDisposition: "terminal",
    }),
    detail + " | retry: terminal",
  );
}

function launchFailure(error: Error): GhReadError {
  const code = "code" in error ? error.code : undefined;
  let reason: LaunchReason = "other";
  if (code === "ENOENT") reason = "missing";
  if (code === "EACCES" || code === "EPERM") reason = "permission_denied";
  const errno =
    "errno" in error && int32(error.errno) ? Math.abs(error.errno) : null;
  return helperFailure(
    { kind: "launch", program: "python3", reason, errno },
    `could not start python3: ${reason.replaceAll("_", " ")}`,
  );
}

function invalidEnvelope(helperStatus: number): GhReadError {
  return helperFailure(
    { kind: "bridge_failed", reason: "invalid_envelope", helperStatus },
    "gh bridge returned an invalid diagnostic envelope",
  );
}

function knownSignal(signal: NodeJS.Signals | null): signal is NodeJS.Signals {
  return signal !== null && Object.hasOwn(constants.signals, signal);
}

function splitPages(
  output: Buffer,
  lengths: readonly number[],
): Buffer[] | GhReadError {
  const pages: Buffer[] = [];
  let offset = 0;
  for (const length of lengths) {
    if (length > output.length - offset) return invalidEnvelope(0);
    pages.push(output.subarray(offset, offset + length));
    offset += length;
  }
  return offset === output.length ? pages : invalidEnvelope(0);
}

// The synchronous helper owns attempt timeouts and the retry ladder. Use
// readGhSync for a read since a write could have landed despite a failure.
function runHelper(
  mode: "read",
  args: readonly string[],
  options: ReadGhOptions,
): Buffer | GhReadError;
function runHelper(
  mode: "pages",
  args: readonly string[],
  options: ReadGhPagesOptions,
): Buffer[] | GhReadError;
function runHelper(
  mode: "read" | "pages",
  args: readonly string[],
  options: ReadGhOptions & ReadGhPagesOptions,
): Buffer | Buffer[] | GhReadError {
  const budget =
    options.budgetFile === undefined
      ? []
      : ["--budget-file", options.budgetFile];
  let result;
  try {
    result = spawnSync(
      "python3",
      [
        "-I",
        "-S",
        "-c",
        LAUNCH,
        PACKAGE_PYTHON,
        mode,
        ...budget,
        ...(mode === "read" && options.confirmHttpStatus === true
          ? ["--confirm-http-status"]
          : []),
        ...(mode === "pages" && options.jq !== undefined
          ? [`--jq=${options.jq}`]
          : []),
        "--",
        ...args,
      ],
      {
        stdio: ["ignore", "pipe", "pipe"],
        // Log archives can exceed the subprocess API's default buffer.
        maxBuffer: Infinity,
      },
    );
  } catch {
    return helperFailure(
      { kind: "bridge_failed", reason: "other" },
      "could not invoke the gh bridge",
    );
  }
  if (result.error !== undefined) {
    // Bun keeps a positive PID when the helper ran and its output was lost.
    if (result.pid <= 0) return launchFailure(result.error);
    return helperFailure(
      {
        kind: "bridge_failed",
        reason: "other",
        ...(int32(result.status) ? { helperStatus: result.status } : {}),
        ...(knownSignal(result.signal) ? { signal: result.signal } : {}),
      },
      "gh bridge output could not be read",
    );
  }
  if (result.status === null) {
    const signal = result.signal;
    if (knownSignal(signal)) {
      return helperFailure(
        { kind: "bridge_failed", reason: "terminated", signal },
        `gh bridge was killed by ${signal}`,
      );
    }
    return helperFailure(
      { kind: "bridge_failed", reason: "terminated" },
      "gh bridge was terminated",
    );
  }
  if (result.status !== 0 && result.status !== 1) {
    return helperFailure(
      {
        kind: "bridge_failed",
        reason: "unexpected_exit",
        helperStatus: result.status,
      },
      `gh bridge exited ${result.status}`,
    );
  }
  const protocol = decodeProtocol(result.stderr);
  if (
    protocol === undefined ||
    (result.status === 0
      ? protocol.final.kind !== (mode === "read" ? "done" : "pages")
      : protocol.final.kind !== "failure") ||
    (result.status === 1 && result.stdout.length !== 0)
  ) {
    return invalidEnvelope(result.status);
  }
  const output =
    protocol.final.kind === "pages"
      ? splitPages(result.stdout, protocol.final.lengths)
      : result.stdout;
  if (output instanceof GhReadError) return output;
  for (const retry of protocol.retries) {
    process.stderr.write(
      `::warning::gh request failed, retrying in ${retry.delaySeconds}s: ${retry.message}\n`,
    );
  }
  if (protocol.final.kind !== "failure") return output;
  const { diagnostic, message, childOutput } = protocol.final;
  process.stderr.write(`::error::${message}\n`);
  return new GhReadError(INTERNAL, diagnostic, message, childOutput);
}

export function readGhSync(
  args: readonly string[],
  options: ReadGhOptions = {},
): Buffer {
  const result = runHelper("read", args, options);
  // Do not retain the captured control frame when raising a package error.
  if (result instanceof GhReadError) throw result;
  return result;
}

export function readGhPagesSync(
  endpoint: string,
  options: ReadGhPagesOptions = {},
): Buffer[] {
  const result = runHelper("pages", [endpoint], options);
  if (result instanceof GhReadError) throw result;
  return result;
}
