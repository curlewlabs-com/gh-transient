// readGhSync against the real command and a stand-in `gh` on PATH. Which
// failures are re-issued is the Python suite's; these cover what the
// TypeScript side adds: the bytes come back whole, the command's verdict
// becomes a thrown error whichever way the command failed, its annotations
// reach the caller's stderr, the options reach the command, and the Python
// that runs is the copy released beside this file over the standard library,
// whatever the caller's import path holds.

import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";
import * as childProcess from "node:child_process";
import {
  chmodSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, join } from "node:path";
import { inspect } from "node:util";

import {
  GhReadError,
  readGhPagesSync,
  readGhSync,
} from "@curlewlabs-com/gh-transient";

const ARCHIVE = Buffer.from([0x50, 0x4b, 0x03, 0x04, 0xff, 0x0d, 0x0a, 0x00]);

const FAKE_GH = `#!/bin/sh
echo call >> "$FAKE_GH_CALLS"
case "$FAKE_GH_MODE" in
  archive) printf 'PK\\003\\004\\377\\r\\n\\000' ;;
  refused) echo 'gh: Not Found (HTTP 404)' >&2; exit 1 ;;
  graphql-error)
    printf 'HTTP/2.0 200\\nContent-Type: application/json\\r\\n\\r\\n{"errors":[{"type":"NOT_FOUND","message":"body-canary"}]}'
    echo 'gh: body-canary' >&2
    exit 1 ;;
  busy) echo 'gh: Server Error (HTTP 502)' >&2; exit 1 ;;
  tls) echo 'Get "https://example.invalid/?tls-canary": tls: failed to verify certificate: x509: OSStatus -26276' >&2; exit 1 ;;
  exit-1) exit 1 ;;
  exit-4) exit 4 ;;
  credentials-missing)
    echo 'gh: To use GitHub CLI in automation, set the GH_TOKEN environment variable.' >&2
    exit 4 ;;
  signaled) kill -TERM "$$" ;;
  framed)
    test "$2" = "--include" || exit 89
    printf 'HTTP/1.1 422 Unprocessable Content\\nX-Download-URL: https://example.invalid/?header-canary\\r\\n\\r\\nbody-canary'
    echo 'gh: stderr-canary (HTTP 404)' >&2
    exit 1 ;;
  rate-unknown|rate-named)
    test "$2" = "--include" || exit 89
    attempt=retry
    test "$(wc -l < "$FAKE_GH_CALLS")" -eq 1 || attempt=terminal
    if [ "$FAKE_GH_MODE" = rate-named ]; then
      printf 'HTTP/1.1 403 Forbidden\\nContent-Type: application/json\\r\\n\\r\\n{"message":"You have exceeded a secondary rate limit.","fixture":"%s-body-canary"}' "$attempt"
      echo 'gh: You have exceeded a secondary rate limit. (HTTP 403)' >&2
    else
      printf 'HTTP/1.1 429 Too Many Requests\\n\\r\\n%s-body-canary' "$attempt"
    fi
    printf '%s-stderr-canary\\n' "$attempt" >&2
    exit 1 ;;
  framed-archive)
    test "$2" = "--include" || exit 89
    printf 'HTTP/1.1 200 OK\\nX-Empty: yes\\r\\n\\r\\nPK\\003\\004\\377\\r\\n\\000' ;;
  pages|pages-failure|pages-retry)
    test "$2" = "--include" || exit 89
    test "$4" = "--jq=." || exit 89
    case "$3" in
      'https://api.github.com/example?per_page=100')
        printf 'HTTP/1.1 200 OK\\nLink: <https://api.github.com/example?page=2>; rel="next"\\r\\n\\r\\nfirst-page-canary' ;;
      'https://api.github.com/example?page=2')
        if [ "$FAKE_GH_MODE" = pages-retry ] && [ "$(wc -l < "$FAKE_GH_CALLS")" -eq 2 ]; then
          printf 'HTTP/1.1 502 Bad Gateway\\n\\r\\n'
          exit 1
        fi
        if [ "$FAKE_GH_MODE" = pages-failure ]; then
          printf 'HTTP/1.1 404 Not Found\\n\\r\\nlast-page-canary'
          exit 1
        fi
        printf 'HTTP/1.1 200 OK\\n\\r\\nPK\\003\\004\\377\\r\\n\\000' ;;
      *) exit 89 ;;
    esac ;;
  # gh's parent is the command's Python, so this kills the command itself.
  kill-command) kill -KILL "$PPID" ;;
esac
`;

let dir: string;
const saved = { ...process.env };

function calls(): number {
  try {
    return readFileSync(join(dir, "calls"), "utf8").split("\n").filter(Boolean)
      .length;
  } catch {
    return 0;
  }
}

function pythonExecutable(): string {
  const interpreter = Bun.spawnSync([
    "python3",
    "-I",
    "-c",
    "import sys; print(sys.executable)",
  ]);
  expect(interpreter.exitCode).toBe(0);
  return interpreter.stdout.toString().trim();
}

beforeEach(() => {
  dir = mkdtempSync(join(tmpdir(), "gh-transient-"));
  mkdirSync(join(dir, "bin"));
  writeFileSync(join(dir, "bin", "gh"), FAKE_GH);
  chmodSync(join(dir, "bin", "gh"), 0o755);
  process.env["PATH"] = `${join(dir, "bin")}${delimiter}${saved["PATH"] ?? ""}`;
  process.env["FAKE_GH_CALLS"] = join(dir, "calls");
  delete process.env["PYTHONPATH"];
});

afterEach(() => {
  process.env = { ...saved };
  rmSync(dir, { recursive: true, force: true });
});

function thrownBy(read: () => unknown): GhReadError {
  let thrown: unknown;
  try {
    read();
  } catch (error) {
    thrown = error;
  }
  expect(thrown).toBeInstanceOf(GhReadError);
  return thrown as GhReadError;
}

function helper(control: string, status: number, output = ""): void {
  const binary = join(dir, "bin", "python3");
  writeFileSync(
    binary,
    `#!/bin/sh
printf '%s' "$BRIDGE_CONTROL" >&2
printf '%s' "$BRIDGE_STDOUT"
exit ${status}
`,
  );
  chmodSync(binary, 0o755);
  process.env["BRIDGE_CONTROL"] = control;
  process.env["BRIDGE_STDOUT"] = output;
}

function pythonWithPrelude(prelude: string): void {
  process.env["REAL_PYTHON"] = pythonExecutable();
  process.env["BRIDGE_PRELUDE"] = prelude;
  const binary = join(dir, "bin", "python3");
  writeFileSync(
    binary,
    `#!/bin/sh
test "$1" = "-I" && test "$2" = "-S" && test "$3" = "-c" || exit 2
launch=$4
shift 4
exec "$REAL_PYTHON" -I -S -c "$BRIDGE_PRELUDE
$launch" "$@"
`,
  );
  chmodSync(binary, 0o755);
}

describe("readGhSync", () => {
  test("returns the bytes gh wrote", () => {
    // A run's log archive is a zip; a decoded or newline-normalized copy is
    // one the caller cannot open.
    process.env["FAKE_GH_MODE"] = "archive";
    expect(readGhSync(["api", "x"]).equals(ARCHIVE)).toBe(true);
  });

  test("throws the command's error at once when GitHub answered", () => {
    process.env["FAKE_GH_MODE"] = "refused";
    let thrown: unknown;
    try {
      readGhSync(["api", "x"]);
    } catch (error) {
      thrown = error;
    }
    expect(thrown).toBeInstanceOf(GhReadError);
    const message = (thrown as GhReadError).message;
    expect(message).toContain("gh exited 1");
    expect(message).toContain("cli: unclassified");
    // A caller that logs the message must not raise a second annotation.
    expect(message.startsWith("::error::")).toBe(false);
    expect(calls()).toBe(1);
  });

  test("distinguishes gh failures with empty stderr by their exit codes", () => {
    // The Python command exits 1 for both failures.
    for (const code of [1, 4]) {
      process.env["FAKE_GH_MODE"] = `exit-${String(code)}`;
      expect(
        thrownBy(() => readGhSync(["api", "x"])).diagnostic.outcome,
      ).toEqual({
        kind: "exited",
        exitCode: code,
      });
    }
  });

  test("returns the body bytes after the opted-in status frame", () => {
    process.env["FAKE_GH_MODE"] = "framed-archive";
    expect(
      readGhSync(["api", "x"], { confirmHttpStatus: true }).equals(ARCHIVE),
    ).toBe(true);
  });

  test("a signaled gh preserves its signed result separately from a helper failure", () => {
    process.env["FAKE_GH_MODE"] = "signaled";
    expect(thrownBy(() => readGhSync(["api", "x"])).diagnostic.outcome).toEqual(
      {
        kind: "exited",
        exitCode: -15,
      },
    );
  });

  test("keeps raw arguments and response data behind the unsafe accessor", () => {
    process.env["FAKE_GH_MODE"] = "framed";
    const written: string[] = [];
    const spy = spyOn(process.stderr, "write").mockImplementation((chunk) => {
      written.push(String(chunk));
      return true;
    });
    let error: GhReadError;
    try {
      error = thrownBy(() =>
        readGhSync(["api", "argv-canary"], { confirmHttpStatus: true }),
      );
    } finally {
      spy.mockRestore();
    }
    expect(error.diagnostic).toEqual({
      outcome: { kind: "exited", exitCode: 1 },
      facts: [
        { kind: "http", status: 422 },
        { kind: "cli", reason: "unclassified" },
      ],
      retryDisposition: "terminal",
    });
    for (const value of [
      error.diagnostic,
      error.diagnostic.outcome,
      error.diagnostic.facts,
      ...error.diagnostic.facts,
    ]) {
      expect(Object.isFrozen(value)).toBe(true);
    }
    expect(error.cause).toBeUndefined();
    expect(written.join("")).toContain("::error::");
    for (const surface of [
      error.message,
      String(error),
      error.stack,
      inspect(error),
      JSON.stringify(error),
      ...written,
    ]) {
      for (const marker of [
        "argv-canary",
        "header-canary",
        "body-canary",
        "stderr-canary",
      ]) {
        expect(surface ?? "").not.toContain(marker);
      }
    }
    const raw = error.unsafeChildOutput();
    expect(raw.stdout.toString()).toBe(
      "HTTP/1.1 422 Unprocessable Content\nX-Download-URL: https://example.invalid/?header-canary\r\n\r\nbody-canary",
    );
    expect(raw.stderr.toString()).toBe("gh: stderr-canary (HTTP 404)\n");
    expect(calls()).toBe(1);
  });

  test("passes the command's annotations on to stderr", () => {
    // A workflow log shows the retry warnings and the error only if they
    // reach the caller's stderr; the thrown error alone is not an annotation.
    process.env["FAKE_GH_MODE"] = "busy";
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "0\n");
    const written: string[] = [];
    const spy = spyOn(process.stderr, "write").mockImplementation((chunk) => {
      written.push(String(chunk));
      return true;
    });
    try {
      thrownBy(() => readGhSync(["api", "x"], { budgetFile }));
    } finally {
      spy.mockRestore();
    }
    expect(written.join("")).toContain("::error::");
  });

  test("reports the native CLI credential setup failure", () => {
    process.env["FAKE_GH_MODE"] = "credentials-missing";
    const error = thrownBy(() => readGhSync(["issue", "list"]));
    expect(error.diagnostic.facts).toEqual([
      { kind: "auth", reason: "cli_credentials_missing" },
    ]);
    expect(error.message).toBe(
      "gh exited 4 | auth: cli credentials missing | retry: terminal",
    );
  });

  test("carries a certificate fact and its number through the wire", () => {
    process.env["FAKE_GH_MODE"] = "tls";
    delete process.env["https_proxy"];
    delete process.env["HTTPS_PROXY"];
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "0\n");
    const error = thrownBy(() => readGhSync(["api", "x"], { budgetFile }));
    expect(error.diagnostic.facts).toEqual([
      {
        kind: "transport",
        reason: "tls_certificate",
        certificateReason: "platform_trust",
        osStatus: -26276,
      },
    ]);
    expect(error.message).not.toContain("tls-canary");
    expect(error.unsafeChildOutput().stderr.toString()).toContain("tls-canary");
  });

  test("carries the GraphQL cause through the bundled bridge without its message", () => {
    process.env["FAKE_GH_MODE"] = "graphql-error";
    const error = thrownBy(() =>
      readGhSync(["api", "graphql"], { confirmHttpStatus: true }),
    );
    expect(error.diagnostic.outcome).toEqual({ kind: "exited", exitCode: 1 });
    expect(error.diagnostic.facts).toContainEqual({
      kind: "graphql_error",
      errorType: "NOT_FOUND",
    });
    expect(error.message).toContain("graphql: NOT_FOUND");
    expect(error.message).not.toContain("body-canary");
    expect(calls()).toBe(1);
  });

  test("throws, naming the exit status, when the command refuses its arguments", () => {
    // A failure the command reports without an error annotation (here its
    // usage error) must still be a GhReadError, not a read that returned.
    const message = thrownBy(() => readGhSync([])).message;
    expect(message).toContain("exited 2");
    expect(calls()).toBe(0);
  });

  test("throws, naming the signal, when the command is killed", () => {
    // A command that dies mid-read printed no verdict, so the caller must get
    // a GhReadError that says how it ended, never the partial stdout.
    process.env["FAKE_GH_MODE"] = "kill-command";
    const message = thrownBy(() => readGhSync(["api", "x"])).message;
    expect(message).toContain("was killed by SIGKILL");
    expect(calls()).toBe(1);
  });

  test("throws when python3 cannot be started", () => {
    process.env["PATH"] = join(dir, "bin");
    const error = thrownBy(() => readGhSync(["api", "x"]));
    expect(error.message).toContain("could not start python3: missing");
    expect(error.diagnostic.outcome).toMatchObject({
      kind: "launch",
      program: "python3",
      reason: "missing",
    });
    expect(error.cause).toBeUndefined();
    expect(calls()).toBe(0);
  });

  test("reports no child exit code when gh cannot be started", () => {
    // Resolve the interpreter while any tools its launcher needs are on PATH.
    const interpreter = pythonExecutable();
    const bin = join(dir, "bin");
    rmSync(join(bin, "gh"));
    symlinkSync(interpreter, join(bin, "python3"));
    process.env["PATH"] = bin;
    const error = thrownBy(() => readGhSync(["api", "x"]));
    expect(error.message).toStartWith("could not start gh: missing (errno 2)");
    expect(error.message).toContain("retry: terminal");
    expect(error.diagnostic.outcome).toEqual({
      kind: "launch",
      program: "gh",
      reason: "missing",
      errno: 2,
    });
  });

  test("passes the budget file to the command", () => {
    // With no retries left in the file, a read GitHub failed to serve fails
    // at its first failure instead of waiting out the ladder.
    process.env["FAKE_GH_MODE"] = "busy";
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "0\n");
    expect(() => readGhSync(["api", "x"], { budgetFile })).toThrow(GhReadError);
    expect(calls()).toBe(1);
  });

  // A different interpreter can fail before it opens the control channel.
  // Use the entry point to verify those bytes are never displayed.

  test("rejects malformed control data without emitting stderr or child output", () => {
    const failure = {
      version: 1,
      kind: "failure",
      message: "gh exited 4 | cli: unclassified | retry: terminal",
      diagnostic: {
        outcome: { kind: "exited", exitCode: 4 },
        facts: [{ kind: "cli", reason: "unclassified" }],
        retryDisposition: "terminal",
      },
      stdout: "",
      stderr: "",
    };
    const retry = {
      version: 1,
      kind: "retry",
      delaySeconds: 5,
      message: failure.message,
      diagnostic: failure.diagnostic,
    };
    const inputs = [
      "interpreter-canary\n",
      JSON.stringify({ ...failure, version: 2 }) + "\n",
      JSON.stringify({ ...failure, message: "argv-canary" }) + "\n",
      JSON.stringify({
        ...failure,
        message: "gh exited 4 | HTTP 422 | retry: terminal",
        diagnostic: {
          ...failure.diagnostic,
          facts: [{ kind: "http", status: 404 }],
        },
      }) + "\n",
      JSON.stringify(retry) + "\n" + JSON.stringify(failure) + "\n",
      JSON.stringify({ ...failure, stdout: "*invalid-base64*" }) + "\n",
      JSON.stringify({ ...failure, delaySeconds: 5 }) + "\n",
      JSON.stringify({
        ...retry,
        stdout: "",
        message: "gh exited 4 | cli: unclassified | retry: ordinary",
        diagnostic: { ...failure.diagnostic, retryDisposition: "ordinary" },
      }) +
        "\n" +
        JSON.stringify(failure) +
        "\n",
      JSON.stringify({
        ...failure,
        diagnostic: {
          ...failure.diagnostic,
          facts: [{ kind: "http", status: "body-canary" }],
        },
      }) + "\n",
      JSON.stringify(failure),
      JSON.stringify(failure) + "\n" + JSON.stringify(failure) + "\n",
    ];
    const spy = spyOn(process.stderr, "write").mockImplementation(() => true);
    try {
      for (const input of inputs) {
        helper(input, 1);
        const error = thrownBy(() => readGhSync(["api", "argv-canary"]));
        expect(error.diagnostic.outcome).toEqual({
          kind: "bridge_failed",
          reason: "invalid_envelope",
          helperStatus: 1,
        });
        expect(error.message).toBe(
          "gh bridge returned an invalid diagnostic envelope | retry: terminal",
        );
        expect(error.unsafeChildOutput().stdout.length).toBe(0);
        expect(error.unsafeChildOutput().stderr.length).toBe(0);
      }
      for (const completion of [
        "",
        JSON.stringify({ ...failure, kind: "done" }) + "\n",
      ]) {
        helper(completion, 0, "body-canary");
        expect(
          thrownBy(() => readGhSync(["api", "x"])).diagnostic.outcome,
        ).toEqual({
          kind: "bridge_failed",
          reason: "invalid_envelope",
          helperStatus: 0,
        });
      }
      expect(spy).not.toHaveBeenCalled();
    } finally {
      spy.mockRestore();
    }
  });

  test("replays a warning from the bundled interpreter after a real retry", () => {
    // Patch only the test interpreter's sleep so the real bridge writes the
    // warning after the retry loop spends the shared budget.
    pythonWithPrelude("import time; time.sleep = lambda _: None");
    process.env["FAKE_GH_MODE"] = "busy";
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "1\n");
    const spy = spyOn(process.stderr, "write").mockImplementation(() => true);
    try {
      const error = thrownBy(() => readGhSync(["api", "x"], { budgetFile }));
      expect(error.diagnostic.retryDisposition).toBe("ordinary");
      expect(calls()).toBe(2);
      expect(spy).toHaveBeenCalledTimes(2);
      expect(spy).toHaveBeenNthCalledWith(
        1,
        "::warning::gh request failed, retrying in 5s: gh exited 1 | cli: unclassified | retry: ordinary\n",
      );
    } finally {
      spy.mockRestore();
    }
  });

  test("carries an attempt timeout and exact partial bytes through Python", () => {
    // Inject Python's subprocess timeout result at the child boundary so
    // partial capture is deterministic on every runner.
    pythonWithPrelude(`import subprocess
def expire(command, **options):
    raise subprocess.TimeoutExpired(
        command, options["timeout"], output=b"partial\\xff", stderr=b"stderr-canary"
    )
subprocess.run = expire`);
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "0\n");
    const error = thrownBy(() =>
      readGhSync(["api", "argv-canary"], { budgetFile }),
    );
    expect(error.diagnostic.outcome).toEqual({
      kind: "timeout",
      limitMs: 30000,
    });
    expect(error.diagnostic.retryDisposition).toBe("ordinary");
    expect(error.message).not.toContain("stderr-canary");
    expect(error.unsafeChildOutput()).toEqual({
      stdout: Buffer.concat([Buffer.from("partial"), Buffer.from([0xff])]),
      stderr: Buffer.from("stderr-canary"),
    });
  });

  test.each([
    ["rate-unknown", 429, "unknown"],
    ["rate-named", 403, "secondary"],
  ] as const)(
    "preserves confirmed status and scheduled delay for %s",
    (mode, status, scope) => {
      pythonWithPrelude("import time; time.sleep = lambda _: None");
      process.env["FAKE_GH_MODE"] = mode;
      const budgetFile = join(dir, "budget");
      writeFileSync(budgetFile, "1\n");
      const spy = spyOn(process.stderr, "write").mockImplementation(() => true);
      try {
        const error = thrownBy(() =>
          readGhSync(["api", "x"], {
            budgetFile,
            confirmHttpStatus: true,
          }),
        );
        expect(error.diagnostic.retryDisposition).toBe("rate_limit");
        expect(error.diagnostic.facts).toContainEqual({
          kind: "http",
          status,
        });
        expect(error.diagnostic.facts).toContainEqual({
          kind: "rate_limit",
          scope,
        });
        expect(calls()).toBe(2);
        expect(spy).toHaveBeenNthCalledWith(
          1,
          `::warning::gh request failed, retrying in 60s: ${error.message}\n`,
        );
        const stderr =
          mode === "rate-named"
            ? "gh: You have exceeded a secondary rate limit. (HTTP 403)\n"
            : "";
        expect(error.unsafeChildOutput()).toEqual({
          stdout: Buffer.from(
            mode === "rate-named"
              ? 'HTTP/1.1 403 Forbidden\nContent-Type: application/json\r\n\r\n{"message":"You have exceeded a secondary rate limit.","fixture":"terminal-body-canary"}'
              : "HTTP/1.1 429 Too Many Requests\n\r\nterminal-body-canary",
          ),
          stderr: Buffer.from(stderr + "terminal-stderr-canary\n"),
        });
        expect(inspect(spy.mock.calls)).not.toContain("-canary");
      } finally {
        spy.mockRestore();
      }
    },
  );

  test("a helper that ran but lost its output has a fixed bridge failure", () => {
    const output = Buffer.from("raw-output-canary");
    const spawn = spyOn(childProcess, "spawnSync").mockReturnValue({
      pid: 223,
      status: 7,
      signal: null,
      stdout: output,
      stderr: output,
      output: [null, output, output],
      error: new Error("raw-error-canary"),
    });
    try {
      const error = thrownBy(() => readGhSync(["api", "argv-canary"]));
      expect(error.diagnostic.outcome).toEqual({
        kind: "bridge_failed",
        reason: "other",
        helperStatus: 7,
      });
      expect(error.message).toBe(
        "gh bridge output could not be read | retry: terminal",
      );
      expect(error.cause).toBeUndefined();
      expect(error.unsafeChildOutput().stderr.length).toBe(0);
    } finally {
      spawn.mockRestore();
    }
  });

  // A workflow that also uses the action has another release's copy on
  // PYTHONPATH, and a script may run from a directory holding one; running
  // either would pair this file with a classifier it was not released with.
  function anotherRelease(root: string): void {
    const pkg = join(root, "gh_transient");
    mkdirSync(pkg, { recursive: true });
    writeFileSync(join(pkg, "__init__.py"), "");
    writeFileSync(join(pkg, "__main__.py"), "print('another release')\n");
  }

  test("runs the Python released beside it, not one on PYTHONPATH", () => {
    anotherRelease(join(dir, "other"));
    process.env["PYTHONPATH"] = join(dir, "other");
    process.env["FAKE_GH_MODE"] = "archive";
    expect(readGhSync(["api", "x"]).equals(ARCHIVE)).toBe(true);
  });

  test("site startup cannot alter a successful binary read", () => {
    const venv = join(dir, "venv");
    const created = Bun.spawnSync([
      pythonExecutable(),
      "-I",
      "-m",
      "venv",
      "--without-pip",
      venv,
    ]);
    expect(created.exitCode).toBe(0);
    const bin = join(venv, "bin");
    const site = Bun.spawnSync([
      join(bin, "python3"),
      "-I",
      "-c",
      "import site; print(site.getsitepackages()[0])",
    ]);
    expect(site.exitCode).toBe(0);
    // -I still loads this hook and could prefix bytes before the bridge runs.
    writeFileSync(
      join(site.stdout.toString().trim(), "banner.pth"),
      "import sys; print('startup-canary'); print('startup-canary', file=sys.stderr)\n",
    );
    process.env["PATH"] = `${bin}${delimiter}${process.env["PATH"] ?? ""}`;
    process.env["FAKE_GH_MODE"] = "archive";
    expect(readGhSync(["api", "x"]).equals(ARCHIVE)).toBe(true);
  });

  test("no standard module on an inherited PYTHONPATH stands in for the real one", () => {
    // A caller whose PYTHONPATH holds `.` puts its working directory ahead of
    // the standard library; a module there named like one the command imports
    // would run in its place, and this one turns a refused read into a pass.
    writeFileSync(join(dir, "argparse.py"), "raise SystemExit(0)\n");
    process.env["PYTHONPATH"] = ".";
    process.env["FAKE_GH_MODE"] = "refused";
    const before = process.cwd();
    process.chdir(dir);
    try {
      thrownBy(() => readGhSync(["api", "x"]));
    } finally {
      process.chdir(before);
    }
    expect(calls()).toBe(1);
  });

  test("runs the Python released beside it, not one in the working directory", () => {
    anotherRelease(dir);
    process.env["FAKE_GH_MODE"] = "archive";
    const before = process.cwd();
    process.chdir(dir);
    try {
      expect(readGhSync(["api", "x"]).equals(ARCHIVE)).toBe(true);
    } finally {
      process.chdir(before);
    }
  });
});

describe("readGhPagesSync", () => {
  test("returns binary page boundaries through the bundled interpreter", () => {
    process.env["FAKE_GH_MODE"] = "pages";
    expect(
      readGhPagesSync("https://api.github.com/example", { jq: "." }),
    ).toEqual([Buffer.from("first-page-canary"), ARCHIVE]);
    expect(calls()).toBe(2);
  });

  test("throws the later page's diagnostic and withholds earlier bytes", () => {
    process.env["FAKE_GH_MODE"] = "pages-failure";
    const error = thrownBy(() =>
      readGhPagesSync("https://api.github.com/example", { jq: "." }),
    );
    expect(error.diagnostic.facts).toContainEqual({
      kind: "http",
      status: 404,
    });
    expect(error.unsafeChildOutput().stdout.toString()).toContain(
      "last-page-canary",
    );
    expect(error.unsafeChildOutput().stdout.toString()).not.toContain(
      "first-page-canary",
    );
    expect(error.message).not.toContain("-canary");
    expect(calls()).toBe(2);
  });

  test("warns when a later page retries and the collection recovers", () => {
    pythonWithPrelude("import time; time.sleep = lambda _: None");
    process.env["FAKE_GH_MODE"] = "pages-retry";
    const budgetFile = join(dir, "budget");
    writeFileSync(budgetFile, "1\n");
    const spy = spyOn(process.stderr, "write").mockImplementation(() => true);
    try {
      expect(
        readGhPagesSync("https://api.github.com/example", {
          jq: ".",
          budgetFile,
        }),
      ).toEqual([Buffer.from("first-page-canary"), ARCHIVE]);
      expect(calls()).toBe(4);
      expect(readFileSync(budgetFile, "utf8")).toBe("0\n");
      expect(spy).toHaveBeenCalledTimes(1);
      expect(spy).toHaveBeenCalledWith(
        expect.stringContaining("retrying in 5s: gh exited 1 | HTTP 502"),
      );
    } finally {
      spy.mockRestore();
    }
  });

  test.each([1, 9])(
    "rejects a page length of %d for four output bytes",
    (length) => {
      helper(
        JSON.stringify({ version: 1, kind: "pages", lengths: [length] }) + "\n",
        0,
        "data",
      );
      const error = thrownBy(() =>
        readGhPagesSync("https://api.github.com/example"),
      );
      expect(error.diagnostic.outcome).toEqual({
        kind: "bridge_failed",
        reason: "invalid_envelope",
        helperStatus: 0,
      });
    },
  );
});
