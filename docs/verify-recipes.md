# Live E2E Verification and Recipes (`anti-slop verify`)

`gates/verify.py` (exposed as `anti-slop verify` and `anti-slop-verify`) runs real observable Tier 1 checks against your actual application, API server, CLI, or generated artifacts and records their results with an unkeyed SHA-256 checksum.

Use this tool alongside [the 3-tier verification hierarchy](operating-guide.md#3-tier-verification-hierarchy) so an AI coding agent cannot claim completion from isolated, mocked unit tests without exercising the running system.

## Why Tier 1 Live Verification Matters

Unit tests with heavy mocks routinely pass while the real server crashes on startup, an HTTP route returns the wrong JSON shape, a CLI exits non-zero, or a build artifact is empty. `anti-slop verify` closes that gap with zero third-party dependencies:

1. Boots optional background services in isolated POSIX process groups and waits for real readiness signals.
2. Runs real HTTP requests, CLI invocations, and file artifact checks against the live system.
3. During normal cleanup, sends `SIGTERM` to each managed service process group, then `SIGKILL` if it remains after two seconds. An interrupted verifier or a child that leaves the group can leave a service running.
4. Writes the results, Git HEAD and working-tree fingerprint to `<repo>/.anti-slop/last-verify.json` with an unkeyed SHA-256 checksum.

## Quick Start: One-Shot Ad-Hoc Mode

When you want immediate proof without creating a recipe file, pass ad-hoc flags directly.

### Verify a CLI command

```bash
anti-slop verify \
  --cmd "python3 -m myapp --version" \
  --expect-exit 0 \
  --expect-stdout "myapp 1.0"
```

Multiple checks and assertions are repeatable:

```bash
anti-slop verify \
  --cmd "python3 -m myapp export --format json" \
  --expect-exit 0 \
  --expect-stdout '"status": "ok"' \
  --expect-stderr-not "Traceback" \
  --file "build/export.json"
```

### Boot a local server, verify an HTTP endpoint, and tear down cleanly

```bash
anti-slop verify \
  --start "python3 -m myapp.server --port 18080" \
  --ready-url "http://127.0.0.1:18080/health" \
  --http-get "http://127.0.0.1:18080/api/status" \
  --expect-status 200 \
  --expect-contains '"healthy": true'
```

If you pass `--start` and `--http-get` without an explicit `--ready-url`, `--ready-port`, or `--ready-stdout`, `gates/verify.py` automatically waits for the TCP port of the first `--http-get` URL to accept connections before running checks.

Use `--expect-json '{"service": "api", "healthy": true}'` in ad-hoc mode to run recursive JSON subset matching against the response payload.

## Project Recipe Mode (`<repo>/.anti-slop/verify.json`)

For repeatable verification across agent turns and CI, store a recipe at `<repo>/.anti-slop/verify.json` (or pass `--recipe <path>`). Generate a starter template with:

```bash
anti-slop verify --init-example > .anti-slop/verify.json
```

Run the default recipe from anywhere inside the repository:

```bash
anti-slop verify
anti-slop verify --markdown
anti-slop verify --json
```

### Complete Recipe Example

```json
{
  "services": [
    {
      "name": "api",
      "command": ["python3", "-m", "myapp.server", "--host", "127.0.0.1", "--port", "18080"],
      "cwd": ".",
      "env": {
        "APP_ENV": "test"
      },
      "ready_url": "http://127.0.0.1:18080/health",
      "ready_timeout_s": 20
    }
  ],
  "checks": [
    {
      "id": "health-json",
      "kind": "http",
      "url": "http://127.0.0.1:18080/health",
      "method": "GET",
      "timeout_s": 10,
      "expect_status": 200,
      "expect_json": {
        "status": "ok",
        "dependencies": {
          "db": "up"
        }
      },
      "expect_body_not_contains": ["error"]
    },
    {
      "id": "create-item",
      "kind": "http",
      "url": "http://127.0.0.1:18080/api/items",
      "method": "POST",
      "headers": {
        "X-Request-Source": "verify"
      },
      "json_body": {
        "name": "smoke-item"
      },
      "expect_status": 201,
      "expect_json": {
        "name": "smoke-item"
      }
    },
    {
      "id": "cli-smoke",
      "kind": "cli",
      "command": ["python3", "-m", "myapp.cli", "check"],
      "timeout_s": 30,
      "expect_exit": 0,
      "expect_stdout_contains": ["OK"],
      "expect_stdout_not_contains": ["WARN"],
      "expect_stderr_not_contains": ["Traceback"]
    },
    {
      "id": "dist-artifact",
      "kind": "file",
      "path": "build/report.json",
      "must_exist": true,
      "non_empty": true,
      "contains": ["\"ok\": true"]
    }
  ]
}
```

### Recipe Schema Reference

The development version validates the entire recipe before starting services or commands. Unknown keys, assertions for the wrong check kind and non-finite numbers in a recipe cause exit 2 without writing a receipt. A non-finite number in output under JSON verification fails that check. A service with `ready_status` must include `ready_url`. Ad-hoc assertions require the corresponding check. `--expect-json` applies to HTTP when `--http-get` is present and to command stdout otherwise.

Omit `expect_json` to skip the subset assertion. Setting it to `null` explicitly requires a JSON null. For a file that must be absent, specify only `id`, `kind`, `path` and `must_exist` set to `false`.

#### `services` (optional array)

Each entry boots one background service before checks run and tears down its entire process group in reverse startup order inside `try/finally`.

| Field | Required | Default | Description |
|---|---|---|---|
| `name` | Yes | | Unique service label used in reports and logs. |
| `command` | Yes | | List of argv strings (`shell=False`) or a shell command string (`shell=True`). |
| `cwd` | No | repo root | Working directory, resolved relative to the repository root. |
| `env` | No | `{}` | Extra string environment variables merged with the current environment. |
| `ready_url` | No | `null` | HTTP URL polled until it returns `2xx`/`3xx` (or `ready_status` if set). |
| `ready_port` | No | `null` | TCP port polled on `ready_host` (default `127.0.0.1`) until it accepts connections. |
| `ready_stdout` | No | `null` | Substring waited for in the service's combined stdout and stderr stream. |
| `ready_status` | No | `null` | Exact HTTP status required by `ready_url` (overrides default `200..399`). |
| `ready_timeout_s` | No | `20` | Seconds to wait for readiness before failing startup with exit code `2`. |

If a service exits before becoming ready, `gates/verify.py` aborts immediately instead of waiting for the full timeout, tears down any previously started services, and exits `2` with the captured log tail.

#### `checks` (required non-empty array)

Every check requires a unique `id` and a `kind` of `"http"`, `"cli"`, or `"file"`.

**`http` check fields:**

| Field | Default | Description |
|---|---|---|
| `url` | required | Target `http://` or `https://` URL. Localhost requests bypass system proxies. |
| `method` | `"GET"` | HTTP verb (case-insensitive). |
| `headers` | `{}` | Optional HTTP request headers. |
| `body` | `null` | Raw UTF-8 request body string (mutually exclusive with `json_body`). |
| `json_body` | `null` | JSON payload serialized automatically with `Content-Type: application/json`. |
| `timeout_s` | `10` | Request timeout in seconds. |
| `max_elapsed_s` | `null` | Optional latency ceiling in seconds (fails check if observed elapsed time exceeds threshold). |
| `expect_status` | `200` | Expected HTTP status integer or list of accepted integers. |
| `expect_json` | omitted | Recursive JSON subset match against the parsed JSON response (strict `bool` vs `int`). |
| `expect_json_rules` | `[]` | List of path-based contract/metric assertions (`path` + `equals`, `not_equals`, `min`, `max`, `min_len`, `max_len`, `contains`, `not_contains`). |
| `expect_body_contains` | `[]` | Substrings that must appear in the response body. |
| `expect_body_not_contains` | `[]` | Substrings forbidden in the response body. |

**`cli` check fields:**

| Field | Default | Description |
|---|---|---|
| `command` | required | List of argv strings or shell command string. |
| `cwd` | repo root | Working directory relative to repo root. |
| `env` | `{}` | Extra string environment variables. |
| `timeout_s` | `30` | Execution timeout in seconds. On timeout, the verifier attempts to terminate the command’s process group. |
| `max_elapsed_s` | `null` | Optional runtime ceiling in seconds to catch silent slow-path fallbacks. |
| `expect_exit` | `0` | Expected integer exit code. |
| `expect_json` | omitted | Optional recursive JSON subset match against parsed CLI stdout. |
| `expect_json_rules` | `[]` | Path-based contract/metric assertions against parsed CLI stdout (e.g., `metrics.throughput_tok_s` `min: 100`, `active_fields` `contains: ["skin_tone", "eye_color"]`). |
| `expect_stdout_contains` | `[]` | Substrings required in stdout. |
| `expect_stdout_not_contains` | `[]` | Substrings forbidden in stdout. |
| `expect_stderr_contains` | `[]` | Substrings required in stderr. |
| `expect_stderr_not_contains` | `[]` | Substrings forbidden in stderr. |

**`file` check fields:**

| Field | Default | Description |
|---|---|---|
| `path` | required | File path resolved relative to the repository root. |
| `must_exist` | `true` | When `true`, file must exist as a regular file; when `false`, path must not exist. |
| `non_empty` | `true` | When `must_exist` is `true`, fail if file size is `0` bytes. |
| `expect_json` | omitted | Optional recursive JSON subset match against parsed JSON file contents. |
| `expect_json_rules` | `[]` | Path-based contract/metric assertions against parsed JSON file contents. |
| `contains` | `[]` | Substrings required in the file's UTF-8 text. |
| `not_contains` | `[]` | Substrings forbidden in the file's UTF-8 text. |

## Checking for drift

Verification writes `.anti-slop/last-verify.json`. Use `--checksum <path>` to choose the location or `--no-checksum` to skip the write. The version 2 record includes the mode (`recipe` or `adhoc`), timestamp, recipe path when applicable, check results, Git HEAD, working-tree fingerprint and an unkeyed `checksum_sha256` over the other fields.

```bash
anti-slop verify --check-checksum
```

The command checks that the saved digest matches, the record says the run passed and the repository fingerprint still matches. In a Git checkout the fingerprint covers status, the diff and non-ignored untracked files. It omits the checksum file and hook telemetry. An edited record or changed working tree can therefore reveal accidental drift.

RC.1 changes how Git produces the diff used in the fingerprint. If an earlier verification covered an uncommitted binary change or a file with a custom diff attribute, re-run the recipe to record its fingerprint with this version.

Anyone who can write the file can invent results and recompute the checksum. Check mode neither executes a recipe nor authenticates its author, contents or execution. To establish that a specific recipe passes, execute that recipe from a trusted checkout.

Version 1 files with `receipt_sha256` remain readable. The CLI accepts the original `--receipt`, `--no-receipt` and `--check-receipt` flags as aliases.

## Outputs and Exit Codes

| Flag | Output |
|---|---|
| (default) | Plain-English summary with service readiness, check pass/fail details, and observed snippets. |
| `--markdown` | PR-ready Markdown evidence table with status, timings, observed outputs, and failure bullets. |
| `--json` | Full structured JSON report (or structured checksum status with `--check-checksum --json`). |

| Exit Code | Meaning |
|---|---|
| `0` | All checks passed, `--init-example` succeeded, or `--check-checksum` matches a recorded pass and the current fingerprint. |
| `1` | One or more checks failed, or `--check-checksum` detected a missing record, recorded failure, stale fingerprint or checksum mismatch. |
| `2` | Invalid recipe JSON/schema, invalid CLI flags, missing recipe file, or background service failed to start. |

## Agent Workflow Pattern

1. Implement the change and run unit or mutation tests (`gates/mutate.py`).
2. Run `anti-slop verify --markdown` (via recipe or ad-hoc `--start` / `--http-get` / `--cmd`) to exercise the defined behavior end to end.
3. Paste the Markdown evidence table into the PR or handoff summary.
4. Before finishing, run `anti-slop verify --check-checksum` to compare the saved repository fingerprint with the current one.
