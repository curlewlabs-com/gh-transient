// The TypeScript way into the command: one `gh` read, re-issued while GitHub
// fails to serve it, run through the Python package this tarball carries.
//
// Nothing here classifies a failure or keeps a ladder. Those live once, in
// src/gh_transient, and this file runs them, so a shape learned from a live
// failure reaches TypeScript callers in the same release that teaches it to
// Python ones. The interpreter runs isolated (-I), so nothing of the caller's
// reaches its import path: not the working directory, not PYTHONPATH or any
// other PYTHON* variable, not the user's site-packages. The one entry put
// there is the package released beside this file, so the Python that runs is
// always that copy over the standard library, whatever else the caller's
// environment or directory carries.
//
// There is no timeout here: the command bounds each attempt and the ladder
// between them (ATTEMPT_TIMEOUT_SECONDS in cli.py, RETRY_DELAYS_SECONDS in
// retry.py), so a call that GitHub keeps failing ends in the command's own
// error. A caller sizes its job's deadline from those.

import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

const PACKAGE_PYTHON = fileURLToPath(new URL("../src", import.meta.url));
// -I ignores PYTHONPATH too, so the program puts the package's directory on
// the import path itself, then runs the command as `python3 -m gh_transient`
// would.
// On failure, stdout is free to carry the child status separately from the
// workflow annotations on stderr. On success it still carries the raw bytes.
const LAUNCH =
  "import sys; sys.path.insert(0, sys.argv.pop(1)); " +
  "from gh_transient.cli import main; sys.exit(main(report_exit_code=print))";
const ERROR_ANNOTATION = "::error::";

export interface ReadGhOptions {
  // A file holding the retries left to every call that names it; see the
  // README's `--budget-file`.
  readonly budgetFile?: string;
}

export class GhReadError extends Error {
  override name = "GhReadError";
  declare readonly exitCode?: number;

  constructor(message?: string, options?: ErrorOptions, exitCode?: number) {
    super(message, options);
    if (exitCode !== undefined) this.exitCode = exitCode;
  }
}

// A spawnSync output as text. It is undefined when the command could not be
// started at all, whatever the type says: Bun and Node both leave stdout and
// stderr unset beside `error` then.
function textOf(output: Buffer | undefined): string {
  return output?.toString() ?? "";
}

// The bytes `gh` wrote to stdout, for a read: a call that creates, comments
// or dispatches may have landed even when it failed, so it never comes here.
// Throws GhReadError when GitHub answered with a failure, when it kept failing
// to serve the read, or when the command could not run.
export function readGhSync(
  args: readonly string[],
  options: ReadGhOptions = {},
): Buffer {
  const call = `gh ${args.join(" ")}`;
  const budget =
    options.budgetFile === undefined
      ? []
      : ["--budget-file", options.budgetFile];
  const result = spawnSync(
    "python3",
    ["-I", "-c", LAUNCH, PACKAGE_PYTHON, "read", ...budget, "--", ...args],
    {
      stdio: ["ignore", "pipe", "pipe"],
      // A run's log archive can be far past the default buffer, which would
      // kill the command partway through writing it.
      maxBuffer: Infinity,
    },
  );
  const stderr = textOf(result.stderr);
  // The command's retry warnings and its error are workflow annotations, so
  // they are passed on as written rather than kept only in the thrown error.
  if (stderr !== "") process.stderr.write(stderr);
  if (result.error !== undefined) {
    throw new GhReadError(
      `${call}: could not run python3 -m gh_transient: ${result.error.message}`,
      { cause: result.error },
    );
  }
  if (result.status !== 0) {
    // The command's error line already names the call and gh's message. It is
    // taken without its annotation prefix, so a caller that logs the message
    // in a workflow does not raise the same annotation twice.
    const reported = stderr
      .split("\n")
      .filter((line) => line.startsWith(ERROR_ANNOTATION))
      .pop();
    if (reported !== undefined) {
      const code = textOf(result.stdout).trim();
      throw new GhReadError(
        reported.slice(ERROR_ANNOTATION.length),
        undefined,
        /^-?\d+$/.test(code) ? Number(code) : undefined,
      );
    }
    const how =
      result.status === null
        ? `was killed by ${String(result.signal)}`
        : `exited ${String(result.status)}`;
    throw new GhReadError(
      `${call}: python3 -m gh_transient ${how}: ${stderr.trim()}`,
    );
  }
  return result.stdout;
}
