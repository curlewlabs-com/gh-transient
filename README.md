# gh-transient

## What it is

A small standard-library Python package that answers one question about a
failed [`gh`](https://cli.github.com/) call: did GitHub fail to serve it, or
did GitHub answer it? A read that GitHub failed to serve is re-issued on a
short, bounded ladder; one that GitHub answered fails at once.

It comes four ways:

- **A classifier**, `is_transient(stderr)`, over the shapes `gh` prints when
  GitHub did not answer: a 5xx or 429 in any of the forms `gh` reports a status
  in, the secondary rate limit's 403, Go URL errors such as timeouts and
  resets, a JSON decoder running out of input, and the GraphQL resolver
  giving up.
- **A retry**, `read_gh(args)`, which runs `gh`, re-issues a read on that
  evidence, and raises `GhError` with a log-safe diagnostic when it keeps failing.
- **A command and a GitHub Action** for workflow shell steps:
  `python3 -m gh_transient read -- <gh arguments>`, with the action putting
  the package on the job's `PYTHONPATH` by default so nothing is installed.
- **A TypeScript function**, `readGhSync(args)`, for scripts under Bun: it runs
  the command and returns the bytes `gh` wrote.

## Why it exists

`gh` has no retry of its own ([cli/cli#7533](https://github.com/cli/cli/issues/7533)).
GitHub's API fails some calls outright - a gateway error, a reset socket, a
GraphQL query that timed out on GitHub's side - and the same call a few seconds
later succeeds. A script that takes one of those failures as final aborts a
deploy, or voids a scheduled report, over a call nobody needed to repeat by
hand.

The usual fixes are worse in one direction or the other. A retry-the-whole-step
action repeats on any failure, so a 404, a bad token or a `jq` filter that no
longer matches costs a ladder of waiting before the failure it already earned,
and it cannot sit inside a script. A loop in shell has no way to tell the two
kinds of failure apart either.

This package tells them apart from what `gh` prints, and it fails closed: a
failure it does not recognise is not transient, so it is reported on the first
attempt exactly as it would be without the package. Every shape it recognises
was taken from a live `gh` failure rather than from a model of `gh`'s output.

`read_gh`, the command and `readGhSync` are for reads. A create, comment or
dispatch that failed may have landed anyway, so use `run_gh` for a mutation.
It runs once. Callers that use `retry_transient` own the decision to re-issue
the supplied operation, which can be a mutation.

## How to use it

These examples describe this checkout. For an installed version, use the
README at its release tag and the install commands from the same release.

### In a workflow step

```yaml
steps:
  - uses: curlewlabs-com/gh-transient@v0
  - name: Read the latest release
    env:
      GH_TOKEN: ${{ github.token }}
    run: |
      tag=$(python3 -m gh_transient read -- api "repos/$GITHUB_REPOSITORY/releases/latest" --jq .tag_name)
      echo "latest: $tag"
```

Copy the full SHA from the commit linked beside your release tag. Use
`uses: curlewlabs-com/gh-transient@<commit-sha> # <tag>`. See the
[latest release](https://github.com/curlewlabs-com/gh-transient/releases/latest).

The action needs no checkout of this repository and installs nothing. By default
it prepends its bundled source to the job's `PYTHONPATH`. A later step's own
`PYTHONPATH` takes precedence. Each retry is a `::warning::` annotation, and a
read GitHub keeps failing is an `::error::` annotation and exit status 1.

Starting with v0.5.0, composite actions can pass the `source-path` output to their
own launcher and set `export-pythonpath: "false"` to preserve the caller's job
environment.

The command writes `gh`'s stdout as bytes, so a
binary read - a run's log archive, a zipball, a release asset - comes through
intact, as JSON and `--jq` output do. With the status opt-in, the command
consumes the initial header block and writes the body bytes.

The command's options:

- `--budget-file PATH` names a file holding the retries left to a whole step.
  Every call the step makes draws from it, so a loop over many records cannot
  spend a full ladder per record. Write the count once at the top of the step;
  a call that finds none left fails at its first failure. Calls sharing one
  file may run at once: each takes its retry under a lock on the file.

```sh
budget=$(mktemp); echo 3 > "$budget"
for pr in $prs; do
  python3 -m gh_transient read --budget-file "$budget" -- pr view "$pr" --json state
done
```

Give the job a `timeout-minutes` that holds one full ladder (below) on top of
its own work, so a read GitHub keeps failing ends in the command's error rather
than a cancelled job.

### From Python

Copy the command from your chosen release's notes. For the current tag, see the
[latest release](https://github.com/curlewlabs-com/gh-transient/releases/latest).

```sh
python3 -m pip install "gh-transient @ git+https://github.com/curlewlabs-com/gh-transient@<tag>"
```

```python
from gh_transient import GhError, read_gh, run_gh

try:
    body = read_gh(["api", "repos/OWNER/REPO/actions/runs", "--jq", ".total_count"])
except GhError as error:
    raise SystemExit(f"could not read runs: {error}")

run_gh(["issue", "comment", "1", "--body", "done"])  # a mutation: once
```

`read_gh` takes these keyword arguments:

- `timeout`: finite, non-negative seconds per attempt, default 60. A
  stalled attempt counts as transient.
- `deadline` and `clock`: a budget several reads share. No wait starts that
  would end past the deadline, and each attempt is cut off by the time left.
- `may_retry`: asked before each wait, so several reads can share a count.
- `on_retry` and `sleep`: hooks for logging and for tests.
- `stdin`: text written to gh's standard input on every attempt, for a body
  read with `--input -`, such as `gh api graphql --input -`.
- `env`: replaces gh's inherited environment, for example to use a token
  of its own with `{**os.environ, "GH_TOKEN": token}`.
- `forward_stderr` forwards stderr from a successful attempt. Failures use
  the safe diagnostic.
- `confirm_http_status=True` enables independently framed status evidence
  on a single-response `gh api` invocation. The package asks gh for its
  initial header block and returns the body. Use this mode without
  pagination, slurp, verbose output, explicit include, or forced terminal
  paging. Use the equals form for a flag value beginning with a reserved
  option, for example `--template=-id`. The shell command offers the same
  mode with `--confirm-http-status`.

`run_gh` and `run_gh_bytes` take the same attempt options, including `cwd`.
Use `run_gh_bytes` for binary output or custom decoding. When a caller has
an existing retry policy for a mutation, use `retry_from_http_status=False`
with `confirm_http_status=True`. The response still contributes log-safe
facts. The CLI failure selects the retry budget, and a framed secondary-limit
fact lengthens an authorized wait to at least `RATE_LIMIT_COOLDOWN_SECONDS`.
Framed reads, including pagination, clear `GH_DEBUG` and `DEBUG` in the child.
To inspect gh debug output locally, use a default Python call with
`forward_stderr=True` on success or `unsafe_child_output()` on failure.

`read_gh_pages(api_url, jq=None)` returns REST GET pages in order without
reproducing `gh --paginate`'s joined output. Pass an absolute HTTPS API URL
and put any page-size override in its query. Every page is returned as
bytes, with its own header block removed. Each attempt has one timeout
for the full read, and a later failure discards all earlier pages.

Before calling gh, the package requires HTTPS targets with no gh
placeholders and rejects next links that change the original API origin
or repeat a target. The package adds no redirect policy to gh, and the
diagnostic describes the final response gh returns.

Leave forced terminal mode and colors off for pagination.

`GhError.diagnostic` records the outcome, typed facts, and retry
disposition. Import outcome and fact variants from `gh_transient.diagnostic`.
Match an `Exited` outcome for the exact child exit code. gh-transient never
produces a `ResponseFact` or a `ResponseReason` (TypeScript
`kind: "response"`), because no captured response attributes a truncation or a
GraphQL resolver failure; only a diagnostic a caller builds itself can carry
one. The next minor release removes them.
`str(error)` is safe for logs. For explicit inspection,
`error.unsafe_child_output()` returns the original stdout and stderr
bytes, including partial bytes on timeout. They may contain credentials
and signed URLs and must not be logged. Failure to decode a successful read
or to forward its stderr produces a terminal diagnostic. For a completed
opted-in response, that failure's unsafe capture contains the body after
header removal.

The diagnostic describes a failed attempt. Keep operation labels and response
validation in the caller. A caller that needs the actual HTTP status can opt
in and branch on `error.diagnostic.confirmed_http_status`. The status
describes the response gh used, including a cached response when `--cache`
is enabled.

Launch failures, timeouts, and exhausted deadlines keep their existing retry
policy even when headers arrived. Under the default framed policy, a confirmed
429 or a confirmed 403 with attributable secondary-limit evidence takes the rate-limit
cooldown. A confirmed 5xx takes the ordinary ladder. A confirmed 2xx or the
absence of a complete frame leaves the existing failure policy in control.
Other confirmed statuses are terminal.

Use an unprojected opted-in read for body-derived rate-limit scope or auth
facts, and apply the projection after a successful read. GitHub can append
guidance to the error message. The package uses the statement that opens
the message and recognizes links to the specific rate-limit documentation.
Conflicting claims leave the scope unknown. A read with a
projection option, even an empty filter, can confirm the status from the
header block, with no body-derived facts.
Its confirmed 403 is terminal and its confirmed 429 takes the cooldown.
Use an unambiguous spelling such as `--header=Accept:application/json` when
an attached short-option value could look like a projection flag.

An unprojected GraphQL error envelope can also supply `GraphQLErrorFact`
values such as `NOT_FOUND`. The diagnostic renders recognized type names
only and retains the existing retry decision.

Under the default framed policy, a confirmed status can decide the retry even
when the error body is cut short.
A 403 without secondary-limit evidence stays terminal, a 429 takes the
cooldown, and a 5xx takes the ordinary ladder. A delivered body that parses
as a whole error object can supply facts even if the transfer ended early.
The capture cannot distinguish a short transfer from a bodyless response or
a body gh withheld, so it supplies no truncation fact.

A caller that keeps its own error type around its own `gh` runner can use the
pieces separately: `is_transient(stderr)` to classify, and
`retry_transient(attempt, transient)` for the ladder.
Starting with v0.5.0, callers that budget for an additional attempt can select
`separate_rate_limit_cooldown=True` on `retry_transient`. When the caller's
`transient(error)` admits a rate-limit failure under the configured policy, it gets a
single `RATE_LIMIT_COOLDOWN_SECONDS` wait independent of the ordinary ladder.
For a caller-owned exception, the adapter reads this evidence from its
string `stderr` attribute.
A repeated rate-limit reply ends the call.

### From TypeScript

Copy the command from your chosen release's notes. For the current tag, see the
[latest release](https://github.com/curlewlabs-com/gh-transient/releases/latest).

```sh
bun add "https://github.com/curlewlabs-com/gh-transient/releases/download/<tag>/curlewlabs-com-gh-transient-<version>.tgz"
```

The tarball ships the matching Python package and needs `python3` on `PATH`.

```ts
import { readGhSync } from "@curlewlabs-com/gh-transient";

const archive: Buffer = readGhSync([
  "api",
  "repos/OWNER/REPO/actions/runs/RUN_ID/logs",
]);
```

`readGhSync` uses the same retry policy as the shell command and writes
validated retry and terminal annotations to stderr. The interpreter runs
isolated (`python3 -I -S`), which disables site startup and excludes the
caller's working directory and `PYTHONPATH` from its import path. The call
blocks through its attempt and retry budget. Use `budgetFile` to share a retry
budget, or `confirmHttpStatus: true` to opt into a single-response API frame.

`readGhPagesSync(apiUrl, { jq, budgetFile })` returns a `Buffer` per REST page
using the same confirmed status, attempt timeout and retry rules.

`GhReadError.diagnostic` holds an immutable outcome, facts, and retry
disposition. Narrow `diagnostic.outcome.kind` to `"exited"` to read the signed
`exitCode`. A helper launch failure identifies `"python3"` as its program.
An unexpected helper exit, termination, or unreadable diagnostic envelope
has the `"bridge_failed"` outcome. Keep operation labels in the caller.
`unsafeChildOutput()` returns raw buffers for explicit inspection. The
buffers may contain credentials and signed URLs and must not be logged.

## What counts as transient

This table describes the CLI retry hints. Framed calls use the status
precedence described above, or keep the CLI retry policy when
`retry_from_http_status=False`.

| `gh` printed                                                   | Transient                                  |
| -------------------------------------------------------------- | ------------------------------------------ |
| A 429 or any 5xx, in any form `gh` reports a status in         | yes                                        |
| A 403 naming the secondary rate limit                          | yes                                        |
| A 403 for the primary rate limit, or any other 4xx             | no - it is GitHub's answer                 |
| `error connecting to <host>`                                   | yes                                        |
| A Go URL error (`Get "<url>": ...`)                            | yes                                        |
| `unexpected end of JSON input`                                 | yes                                        |
| `unexpected EOF` as the entire stderr diagnostic               | yes                                        |
| `GraphQL: Something went wrong while executing your query ...` | yes                                        |
| The same from `gh api graphql`, `gh: Something went wrong ...` | yes, unless it carries an `(HTTP NNN)`     |
| Any other `GraphQL: ...` line                                  | no - it is how a missing PR or label reads |
| Anything else, a `jq` error included                           | no                                         |

The primary rate limit's 403 is deliberately not retried. Its reset can be an
hour away, which no bounded backoff clears, and a caller that has spent its
budget is better off saying so. (Its 429 form is retried, as every 429 is.)

A subcommand that rewords `gh`'s errors, as `gh secret set` does, is retried
only once a live sample of that wording is in the classifier. Until then its
failures read as unrecognised and fail on the first attempt.

## Known limits of classification

Bare `unexpected EOF` can retry a failed read without a confirmed status or
after a framed 2xx. It is a stderr hint and supplies no fact about the transfer.
Under the default framed policy, a confirmed non-2xx response follows its
status and quota evidence. A framed mutation with `retry_from_http_status=False`
keeps the ordinary retry for this CLI failure.

Evidence guards read the environment as Python sees it at launch, which can
omit changes made only through native `putenv`. Interactive CLI modes can
also relay stderr from a helper. Explicit browser and editor modes leave
the reason unclassified.

For opted-in API calls, forced terminal colors can obscure body evidence.
Leave `CLICOLOR_FORCE` unset to inspect the JSON error envelope.

While a call is in flight, the process holds the caller's arguments and the
captured output in memory. Debuggers and crash reporters that record stack
frame locals on exceptions can capture those values. Configure these tools
to omit locals for this package's frames.

## The retry ladder

A read is attempted, then re-attempted after 5, 20 and 60 seconds: four
attempts at most. The last wait is a minute because GitHub's REST guidance asks
for at least one minute before retrying a secondary rate limit that names no
reset time, so a secondary rate limit skips the shorter waits and is re-issued
once, after the minute. The command line cuts each attempt off at 30 seconds,
so one call's whole ladder fits in a few minutes of a job's timeout.

## Requirements

- Python 3.12 or newer, standard library only.
- `gh` on `PATH`, authenticated as usual (`GH_TOKEN` in a workflow).
- The action runs on Linux and macOS runners.
- The TypeScript entry point is TypeScript source, for Bun. A caller
  type-checks it as part of its own program; CI checks a caller's project
  (`consumer/`) against the release tarball under strict settings with each
  TypeScript release its callers compile with.

## Versioning

Releases are tagged `vMAJOR.MINOR.PATCH`, and those tags are immutable. The
floating `v0` tag follows the latest `v0.x` release, for workflows on `@v0`.
The public contract covers package-root Python exports, the diagnostic types
in `gh_transient.diagnostic`, the command's verb and options, TypeScript
exports, and the action's behavior.
Before 1.0.0 a change to any of them is a minor version, and its release notes
say how to move.

## Development

```sh
python3 -m unittest discover -s tests -t .
python3 -m pip install -r requirements-dev.txt
mypy
bun install --frozen-lockfile
bun run typecheck && bun run test
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the conventions, including what a new
failure shape needs before it joins the classifier.

## License

Licensed under either of

- Apache License, Version 2.0 ([LICENSE-APACHE](LICENSE-APACHE))
- MIT license ([LICENSE-MIT](LICENSE-MIT))

at your option. Releases published under the MIT license alone may also be used
under either license.

### Contribution

By submitting a contribution for inclusion in this project, you agree that it
is dual licensed as above, without any additional terms or conditions.
