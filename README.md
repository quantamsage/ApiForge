# ApiForge

[![CI](https://github.com/quantamsage/ApiForge/actions/workflows/ci.yml/badge.svg)](https://github.com/quantamsage/ApiForge/actions/workflows/ci.yml)
[![Security](https://github.com/quantamsage/ApiForge/actions/workflows/security.yml/badge.svg)](https://github.com/quantamsage/ApiForge/actions/workflows/security.yml)

ApiForge is an AI-assisted API testing platform. You upload an OpenAPI
specification, Claude proposes test scenarios, you review them, and a
deterministic engine executes the approved tests against your API and records
the results. A web dashboard shows statistics, run history and redacted
request/response details, and Claude can optionally explain failed tests.

The split of responsibilities is strict:

- **Claude** analyses the specification, proposes positive, negative and
  edge-case tests (as structured JSON, never code) and, on request, explains
  failures.
- **Application code** parses and validates specifications, validates every
  proposed test, builds and sends HTTP requests, decides `PASSED` / `FAILED` /
  `ERROR` / `SKIPPED`, computes statistics and stores everything. Claude never
  decides whether a test passed.

ApiForge is a single-user developer tool without accounts. Run it on your own
machine (or behind your own authentication) and only test APIs that you own or
are explicitly authorized to test.

## Screenshots

Captured from the running app with `samples/petstore.yaml` and the bundled
mock API. Stored credentials only ever appear as `[REDACTED]`.

![Dashboard with project, test case and run totals, a 90% pass rate and the two most recent runs](docs/screenshots/dashboard.png)
*Dashboard: totals, pass rate and recent runs, computed from stored results.*

![Endpoint explorer for the Sample Pet Store spec, with POST /pets expanded to show its request body, responses and security](docs/screenshots/endpoints.png)
*Endpoint explorer: every operation of the uploaded OpenAPI spec.*

![Test cases page listing 14 AI-generated positive, negative and edge-case tests, all pending review](docs/screenshots/test-cases.png)
*AI-generated tests wait for review; only approved tests are executed.*

![Run #2 with 14 tests: 12 passed and 2 failed, listed with method, endpoint, failure details and timing](docs/screenshots/run.png)
*A test run: counters and per-test outcomes decided by the deterministic engine.*

![Failed result for "Create a pet with valid data": checks with expected and actual values, and the request with the Authorization header redacted](docs/screenshots/result.png)
*A failed result: each check, plus the recorded request with credentials redacted.*

![AI failure analysis of a test that expected 400 but received 422, with confirmed evidence, likely causes, debugging steps and spec differences](docs/screenshots/ai-analysis.png)
*On-demand AI failure analysis, separating evidence from hypotheses.*

<img src="docs/screenshots/run-mobile.png" width="300" alt="Run page on a phone-width screen, with stacked counters and a scrollable results table">

*The run page at phone width (390px).*

## Contents

- [Screenshots](#screenshots)
- [Five-minute demo](#five-minute-demo)
- [Features](#features)
- [Technology stack](#technology-stack)
- [Architecture](#architecture)
- [Installation](#installation)
- [Configuration](#configuration)
- [Database initialization and migrations](#database-initialization-and-migrations)
- [Starting the application](#starting-the-application)
- [Using ApiForge](#using-apiforge)
- [Sample specification and local mock API](#sample-specification-and-local-mock-api)
- [Running the automated tests](#running-the-automated-tests)
- [Security](#security)
- [Supported API specifications](#supported-api-specifications)
- [Known limitations](#known-limitations)

## Five-minute demo

Everything runs locally: the sample spec in `samples/petstore.yaml` describes the
mock API in `scripts/mock_api.py`, so no external service is needed.

```bash
# 1. Install (once)
python -m venv .venv
.venv\Scripts\activate              # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
cp .env.example .env                # Windows cmd: copy .env.example .env
```

2. Edit `.env`:

```bash
SECRET_KEY=<output of: python -c "import secrets; print(secrets.token_urlsafe(32))">
ENCRYPTION_KEY=<output of: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
ANTHROPIC_API_KEY=<your key, optional: without it everything except AI generation/analysis works>
ALLOWED_TARGET_HOSTS=127.0.0.1:9000
ALLOW_PRIVATE_NETWORK_TARGETS=true  # the mock API listens on loopback, which is blocked by default
```

```bash
# 3. Create the database and start both servers (two terminals)
alembic upgrade head
python scripts/mock_api.py                          # terminal 1: mock API on http://127.0.0.1:9000
uvicorn app.main:create_app --factory --port 8000   # terminal 2: ApiForge on http://127.0.0.1:8000
```

4. In the browser at http://127.0.0.1:8000:
   1. **New project**: name `Pet Store`, base URL `http://127.0.0.1:9000`,
      authentication **Bearer token**, token `demo-token`.
   2. **Specification** → upload `samples/petstore.yaml`. Open **Endpoints** to
      browse the six operations.
   3. **Test cases** → **Generate with AI**: select a few endpoints and all three
      categories, start the job and wait for it to finish (the page refreshes).
   4. Review the generated tests: open one, edit it if you like, then select the
      ones you trust and **Approve** them (or **Reject** the others).
   5. **Run tests** → **Run selected tests**. The run page refreshes until it is
      done and shows passed / failed / error / skipped counts.
   6. Open a failed result to see the checks (expected vs actual) and the
      redacted request and response. Click **Analyze with AI** for an
      explanation and suggested debugging steps.
   7. Open the **Dashboard** for overall totals, the pass rate and recent runs.

Without an Anthropic key, skip step 3: the generation page explains that AI is
off. You can still exercise the engine by editing tests by hand once some exist,
and the automated test suite runs the whole workflow with a fake AI.

## Features

- **Projects**: name, description, base URL and authentication (none, bearer
  token, API key in a header or query parameter, Basic auth). Credentials are
  encrypted and never displayed again.
- **OpenAPI import**: JSON or YAML upload, OpenAPI 3.0/3.1 validation with a
  list of every problem found, revisions, a summary page and an endpoint
  explorer (parameters, request bodies, responses, security, search and method
  filter).
- **AI test generation**: endpoints are sent to Claude in small batches; every
  proposed test is validated with Pydantic and against the specification,
  credential-free, de-duplicated and stored as *pending* until you approve it.
- **Review**: filter, inspect, edit (with the same validation), approve, reject
  or reset tests, one by one or in bulk.
- **Execution engine**: approved tests run in a background worker with HTTPX,
  SSRF protections, timeouts, size limits and deterministic validation of status
  codes, JSON structure, required fields, types, schema and conditions.
- **Results**: per-run counters, duration and outcome, run history with filters
  and a pass-rate trend, individual results with checks, redirect chain and
  redacted request/response (copy buttons and raw HTTP view).
- **AI failure analysis**: optional, on-demand explanation of a `FAILED` or
  `ERROR` result that separates confirmed evidence from hypotheses and suggests
  what to investigate. It is stored separately and never changes the result.
- **Dashboard**: projects, test cases, runs, passed/failed/error/skipped totals,
  pass rate and recent runs, all computed with SQL aggregates.

## Technology stack

- Python 3.11+, FastAPI, Jinja2 server-rendered templates, plain CSS and a few
  small static scripts (no frontend framework; everything works without JavaScript)
- SQLite with SQLAlchemy 2 and Alembic migrations
- HTTPX for the execution engine (pinned connections, manual redirects)
- Anthropic Claude API (official `anthropic` SDK) for generation and analysis
- `cryptography` (Fernet) for credential encryption, PyYAML (safe loading)
- pytest for the automated tests

## Architecture

```
Browser ── HTML forms ──> FastAPI routers ──> services ──> SQLAlchemy ──> SQLite
                                 │                │
                                 │                ├── openapi_loader / openapi_parser  (deterministic)
                                 │                ├── test_generator ── ai_service ──> Claude (JSON only)
                                 │                ├── test_runner ── test_executor ── http_client ──> your API
                                 │                │        (network_guard, request_builder,
                                 │                │         response_validator, redaction)
                                 │                └── analysis_service ── ai_service ──> Claude (optional)
                                 └── background tasks: generation jobs and test runs
```

Route handlers only parse input and render output. Validation lives in Pydantic
schemas, business rules in services, and the only module that touches
credentials is `secrets_service`.

```
app/
  main.py              App factory: settings, engine, middleware, routers, error pages, startup recovery
  core/
    config.py          Settings from environment variables / .env
    database.py        Engine (SQLite foreign keys on), session factory, Base with naming convention
    security.py        Fernet SecretBox, CSRF token helpers
    http_headers.py    Security headers, Content-Security-Policy, request size limit
  models/              One SQLAlchemy model per entity
  schemas/             Pydantic schemas: project form, test definitions, AI output
  services/
    project_service.py        Project CRUD, counts, dashboard statistics
    secrets_service.py        Encrypted credential storage (the only code that reads it)
    openapi_loader.py         Safe JSON/YAML loading (no aliases, depth and size limits)
    openapi_parser.py         OpenAPI 3.x validation, local $ref resolution, normalized model
    specification_service.py  Import, revisions, project-scoped lookups
    explorer.py               Grouping/filtering for the endpoint explorer
    ai_service.py             Provider interface and the Anthropic implementation
    test_prompts.py           Generation prompts (delimited, JSON-encoded, untrusted spec text)
    test_generator.py         Batched generation jobs, per-test validation, duplicate detection
    test_validation.py        Checks a test against the specification and project
    test_case_service.py      Listing, review decisions, validated edits
    network_guard.py          Allowlist, IP rules, one-time DNS resolution (SSRF protection)
    request_builder.py        Approved test -> HTTP request; credentials applied at send time
    http_client.py            Connections pinned to the checked IP, manual redirects, size cap, deadline
    response_validator.py     Status code, condition and JSON Schema subset evaluation
    redaction.py              Removes secrets from stored and displayed snapshots
    test_executor.py          Runs one test, classifies PASSED/FAILED/ERROR/SKIPPED
    test_runner.py            Run creation, background worker, recovery, history queries
    result_view.py            Re-redacted, template-safe result views
    analysis_prompts.py       Failure analysis prompt: redacted, delimited, secret-checked
    analysis_service.py       Optional failure analysis with limits and persistence
    db_consistency.py         Database consistency checks
  routers/             dashboard, projects, specifications, test_cases, test_runs
  dependencies.py      DB session, settings, project lookup (404 for unknown or foreign IDs)
  web.py               Template rendering, flash messages, CSRF verification
  templates/, static/  Jinja2 templates, CSS and small static scripts
migrations/            Alembic environment and revisions 0001-0007
samples/petstore.yaml  Sample OpenAPI 3.0 specification
scripts/mock_api.py    Local mock Pet Store API implementing the sample spec
scripts/check_db.py    Database consistency checker
tests/                 pytest suite
```

Data model: `projects` (with `project_secrets` holding the encrypted
credential), `api_specifications` (revisions with raw and parsed content),
`test_cases`, `test_generation_jobs`, `test_runs`, `test_results` and
`ai_analyses`, linked by foreign keys with `ON DELETE CASCADE`. Deleting a
project removes everything that belongs to it; deleting a test case keeps past
results (their link is set to NULL). Check constraints restrict enumerated
values and a partial unique index allows only one active run per project.

Background work (generation jobs and test runs) runs in threads inside the web
process. Each run writes every result and its counters in the same transaction,
so progress survives a crash; at startup, runs and jobs left active by a
previous process are marked failed and their partial results are kept.

## Installation

Requirements: Python 3.11 or newer and `pip` (CI runs the test suite on 3.11, 3.12 and 3.13). No other services are needed.

```bash
git clone <repository-url> ApiForge
cd ApiForge

python -m venv .venv
# Windows (PowerShell or cmd)
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env        # Windows cmd: copy .env.example .env
```

Always activate the virtual environment before running ApiForge, Alembic, the
mock API or the tests. `.env` is listed in `.gitignore`; never commit it.

## Configuration

All settings are read from environment variables or `.env` by
`app/core/config.py`. `.env.example` lists every variable with comments.
Generate the two keys with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"                                   # SECRET_KEY
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"     # ENCRYPTION_KEY
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_NAME` | `ApiForge` | Name shown in page titles |
| `DATABASE_URL` | `sqlite:///./data/apiforge.db` | SQLAlchemy URL; the directory is created if needed |
| `SECRET_KEY` | empty | Signs the session cookie (flash messages, CSRF tokens). If empty, a random key is used and sessions reset on restart |
| `ENCRYPTION_KEY` | empty | Fernet key for stored credentials. Without it, credentials cannot be saved (they are never stored unencrypted). Changing it makes stored credentials unreadable; affected tests are skipped with a clear reason |
| `ANTHROPIC_API_KEY` | empty | Enables AI generation and failure analysis; empty disables both |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | Claude model |
| `AI_EFFORT` | `high` | Reasoning effort: `low`, `medium`, `high`, `xhigh` or `max` |
| `AI_MAX_TOKENS` | `16000` | Output limit per AI request |
| `AI_TIMEOUT_SECONDS` | `180` | Timeout of one generation request |
| `ANALYSIS_TIMEOUT_SECONDS` | `120` | Wall-clock limit of one failure analysis |
| `ANALYSIS_MAX_PER_RESULT` | `3` | Analyses allowed per result |
| `GENERATION_ENDPOINTS_PER_BATCH` | `4` | Endpoints sent to Claude per request |
| `GENERATION_MAX_TESTS_PER_ENDPOINT` | `8` | Upper bound offered on the generation page |
| `GENERATION_MAX_ENDPOINTS_PER_JOB` | `60` | Endpoints per generation job |
| `GENERATION_MAX_TESTS_PER_JOB` | `300` | Tests stored per generation job |
| `REQUEST_TIMEOUT_SECONDS` | `10` | Connect/read/write timeout per request; the whole exchange including redirects is capped at three times this |
| `MAX_RESPONSE_SIZE_BYTES` | `1048576` | Largest response body read; larger responses are an `ERROR` |
| `MAX_UPLOAD_SIZE_MB` | `5` | Specification upload limit; larger request bodies are refused before parsing |
| `WORKER_CONCURRENCY` | `2` | Tests executed concurrently within a run |
| `MAX_REDIRECTS` | `5` | Redirects followed per test, each re-validated |
| `RUN_MAX_TESTS` | `500` | Tests per run |
| `ALLOWED_TARGET_HOSTS` | empty | Comma-separated hosts the engine may call (see below). **Empty disables execution.** Invalid entries stop startup |
| `ALLOW_PRIVATE_NETWORK_TARGETS` | `false` | Allow loopback, private and CGNAT addresses, for testing your own local API only |
| `SESSION_HTTPS_ONLY` | `false` | Mark the session cookie `Secure` when served over HTTPS |

`ALLOWED_TARGET_HOSTS` entries:

```bash
ALLOWED_TARGET_HOSTS=api.example.com           # exact host on the default port (80/443)
ALLOWED_TARGET_HOSTS=*.staging.example.com     # any subdomain (not the apex itself)
ALLOWED_TARGET_HOSTS=api.example.com:8443      # a specific port; "host:*" allows any port
ALLOWED_TARGET_HOSTS=api.example.com,127.0.0.1:9000
```

IPv4 addresses must be written as four decimal numbers (`127.0.0.1`, not
`127.1` or `0x7f.0.0.1`); IPv6 addresses go in brackets (`[::1]:8000`).

## Database initialization and migrations

The schema is managed by Alembic only (the application never calls
`create_all`). With the virtual environment active, from the project root:

```bash
alembic upgrade head                          # create or update the database
alembic check                                 # verify that models and migrations agree
alembic revision --autogenerate -m "message"  # after changing models (developers)
```

| Revision | Content |
| --- | --- |
| `0001` | Initial schema |
| `0002` | Specification revisions and metadata |
| `0003` | Generation jobs, test case provenance and duplicate signatures |
| `0004` | Run test selection and request/response snapshots |
| `0005` | Full AI analysis details and model |
| `0006` | One active run per project (partial unique index; resolves duplicates left by older versions) |
| `0007` | Indexes for dashboard totals, filtered results and recent runs |

Upgrading an existing database keeps all data. To check a database for
inconsistencies (orphaned rows, run counters that disagree with their results,
work left unfinished by a crash):

```bash
python -m scripts.check_db            # report; exit status 1 if errors were found
python -m scripts.check_db --recover  # also mark interrupted runs/jobs as failed (app must be stopped)
```

## Starting the application

```bash
uvicorn app.main:create_app --factory --port 8000
```

Open http://127.0.0.1:8000. Add `--reload` while developing. Uvicorn listens on
`127.0.0.1` by default; keep it that way unless the app is behind your own
authentication.

## Using ApiForge

Every project page has the same section bar: **Overview**, **Specification**,
**Endpoints**, **Test cases**, **Run tests** and **Run history**.

### Creating a project

1. Click **New project** in the top bar.
2. Enter a name, an optional description and the API's base URL (for example
   `https://api.example.com/v1`; `http`/`https` only, no credentials, query or
   fragment).
3. Choose the authentication type and enter the credential: bearer token, API
   key (header or query parameter name plus value), or Basic auth (username and
   password).
4. Save. From the project page you can edit the project (leave the secret blank
   to keep the stored one) or delete it, after a confirmation, together with all
   of its data.

### Uploading an OpenAPI specification

1. Open **Specification** and choose a `.json`, `.yaml` or `.yml` file.
2. The document is validated. If it is rejected, every problem found is listed.
   If it is accepted, the summary shows the API info, servers, security schemes,
   warnings and the endpoints grouped by tag.
3. Open **Endpoints** to explore each operation's merged parameters, request
   body (schema and example), responses and effective security, with search and
   a method filter.

Each upload becomes a new revision and the newest one is active; older revisions
stay viewable. Uploading a file identical to the active revision is refused.

### Generating tests

1. Set `ANTHROPIC_API_KEY` and restart ApiForge.
2. Open **Test cases** → **Generate with AI**. Choose endpoints, categories
   (positive, negative, edge case) and the maximum number of tests per endpoint.
3. The job page refreshes while batches are processed, then shows how many tests
   were created, rejected (each with its reason) and skipped as duplicates.

What happens behind the scenes:

- Endpoints are sent a few at a time (`GENERATION_ENDPOINTS_PER_BATCH`); a failed
  batch is reported and the others continue.
- Claude returns structured JSON describing requests and declarative
  expectations. Nothing it returns is executed, evaluated or rendered as a
  template.
- Every proposed test is validated: shape and size limits (Pydantic); the
  endpoint and method exist in the active specification and belong to the
  batch; path parameters are complete; no credentials or reserved headers;
  valid status codes; a fixed vocabulary of conditions; safe regular
  expressions; category and count limits; and duplicates (a fingerprint of what
  the test does) are refused. A bad test is rejected alone with a reason.
- Only the selected endpoints, security scheme names and the options are sent.
  The base URL and credentials never are. Specification text is treated as
  untrusted data inside a delimited, JSON-encoded section.

Expectation types: `json_path_exists`, `json_path_not_exists`,
`json_path_equals`, `json_path_type`, `json_path_matches`,
`json_array_min_length`, `header_exists`, `body_is_json` and
`matches_response_schema`. Paths use a JSONPath subset: `$`, `$.field`,
`$.items[0].name`.

### Reviewing tests

**Test cases** lists every test with filters by status, category, endpoint and
generation job. Select several to approve, reject or reset them at once, or open
one to inspect and edit its parameters, headers, body, expected status codes and
conditions. Edits go through the same validation as AI output. Only approved
tests can run.

### Executing tests

1. Add the API's host to `ALLOWED_TARGET_HOSTS` and restart ApiForge.
2. Open **Run tests**. The page lists the approved tests and shows the allowlist
   and limits, or explains why a run cannot start (host not allowed, no
   specification, a run already in progress).
3. Select tests and click **Run selected tests**. The run page refreshes until
   the run finishes and shows a progress bar meanwhile.

How results are decided (by the engine only, never by AI):

| Status | Meaning |
| --- | --- |
| `PASSED` | A response arrived and the status code and every condition held |
| `FAILED` | A response arrived but at least one check did not hold (for example 404 when 200 was expected, or a non-JSON body when a JSON field was expected) |
| `ERROR` | No usable response: blocked target, timeout, connection failure, response over the size limit, too many redirects, or a test that is no longer valid |
| `SKIPPED` | The endpoint left the active specification, credentials are missing or unreadable, or the test was rejected or deleted after the run started |

A run's outcome is derived from its counters: `PASSED`, `FAILED` (any failure or
error), `INCOMPLETE` (stopped early), `RUNNING` or `SKIPPED` (nothing executed).

### Inspecting results

The run page shows start and completion times, duration and the counts per
status, with filters. A result page shows each check (expected, actual,
message), the request (method, URL, headers, body, redirect chain) and the
response (status, headers, body, size, time), with copy buttons and a raw HTTP
view. Credentials and sensitive values are redacted when stored and again
before display. **Run history** lists all runs of a project with outcome filters
and a pass-rate trend; the **Dashboard** shows totals across projects.

### AI failure analysis

On a `FAILED` or `ERROR` result, **Analyze with AI** asks Claude for a summary,
likely causes (each marked as *evidence* or *hypothesis* with a confidence),
confirmed evidence, possible explanations, suggested debugging steps and
differences from the specification. The prompt contains the test definition,
the engine's verdict and checks, the redacted and truncated request/response
(base URL replaced by `{BASE_URL}`) and the endpoint from the specification.
The request is refused if any credential or application key could still be
found in it. Analyses are stored separately, listed newest first, reused unless
you click **Re-analyze**, and limited per result. They never change the result
or the run's counters; if the AI is unavailable, slow or returns malformed
output, a message is shown and nothing is stored.

## Sample specification and local mock API

`samples/petstore.yaml` is a small OpenAPI 3.0 document (pets, orders, health
check, bearer and API-key security schemes). `scripts/mock_api.py` implements it
so you can try every feature offline:

```bash
python scripts/mock_api.py                 # http://127.0.0.1:9000
python scripts/mock_api.py --port 9100     # another port
MOCK_API_TOKEN=my-token python scripts/mock_api.py   # change the accepted bearer token (default demo-token)
```

Point a project at it with base URL `http://127.0.0.1:9000`, bearer token
`demo-token`, and allow it in `.env` (then restart ApiForge):

```bash
ALLOWED_TARGET_HOSTS=127.0.0.1:9000
ALLOW_PRIVATE_NETWORK_TARGETS=true
```

Endpoints: `GET/POST /pets`, `GET/DELETE /pets/{petId}` (pets 1 "Rex" and 2
"Tom"; POST and DELETE require the bearer token), `POST /store/orders` and
`GET /health`. It also has endpoints outside the spec that exercise the
engine's protections: `/echo` (reflects headers, to check redaction), `/slow`,
`/big`, `/not-json` and an open `/redirect?to=...`.

## Running the automated tests

```bash
python -m pytest            # whole suite
python -m pytest -q tests/test_end_to_end.py
```

No network access, API keys or running servers are needed. Each test builds a
fresh temporary SQLite database with the real Alembic migrations. Claude is
always replaced by a scripted fake. The engine is tested with an HTTPX mock
transport and scripted DNS answers, and over real sockets against the mock API
started in-process on `127.0.0.1` with an ephemeral port.

The suite covers OpenAPI parsing (valid, invalid, unsupported versions, missing
fields, many endpoints), generation (valid, invalid and incomplete AI JSON,
invalid methods and endpoint references, duplicates, batching), the execution
engine (success, unexpected status, invalid JSON, timeouts, connection failures,
oversized responses, validation, redaction), security (allowlist, private and
special IP ranges, numeric host tricks, redirects, DNS rebinding, proxies, CSRF
on every POST route, project isolation on every route, security headers and CSP,
no credentials in pages, logs, prompts or the database, regex and upload
limits), the database (relationships, cascades, orphans, counters, history,
recovery, migrations from earlier versions, query counts and indexes), the
pages and an end-to-end run of the whole workflow.

## Security

Protections:

- **No code from AI.** AI output is JSON validated by Pydantic and by the
  specification; it is never executed, evaluated or used as a template.
- **Target restrictions (SSRF).** Nothing runs until `ALLOWED_TARGET_HOSTS` is set.
  Every request and every redirect hop must match the allowlist (scheme, host and
  port). The host is resolved once and every address must pass the IP rules:
  cloud metadata, link-local, multicast, reserved, unspecified and `0.0.0.0/8`
  addresses are always blocked; loopback, private, CGNAT, site-local and other
  non-public addresses are blocked unless `ALLOW_PRIVATE_NETWORK_TARGETS=true`.
  IPv4-mapped, NAT64, 6to4 and Teredo IPv6 forms are unwrapped first, and
  non-standard IPv4 notations (`127.1`, `0177.0.0.1`, `0x7f.1`, `2130706433`) are
  rejected.
- **DNS rebinding.** The connection goes to the exact IP that was checked; the
  `Host` header and TLS SNI/certificate verification use the real name.
- **Redirects** are followed by the engine itself, re-checked hop by hop, with
  credentials only re-sent to the same origin. Environment proxies are ignored.
- **Limits.** Request timeouts and an overall deadline, a streamed response size
  cap, uncompressed responses, a cap on redirects, and bounded regular
  expressions (no nested quantifiers, alternation repeats or back-references, a
  budget of unbounded and optional quantifiers, and at most 1,000 characters
  matched).
- **Credentials** are encrypted with Fernet in a separate table, applied only
  when a request is built, never rendered, never logged (HTTPX request logging is
  silenced), never sent to Claude, and redacted from stored and displayed
  requests and responses (raw, URL-encoded and derived Basic forms, sensitive
  header and parameter names, secret-looking JSON keys, `Bearer`/`key=value`
  text).
- **Web protections.** Session-bound CSRF tokens on every POST form (verified by
  a test generated from the route table), project-scoped lookups that return 404
  for IDs from other projects, a strict Content-Security-Policy (only same-origin
  scripts and styles, no inline code, no framing, same-origin form targets),
  `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`, `Cache-Control: no-store` on pages, a generic
  error page without stack traces, and request bodies larger than the upload
  limit refused before parsing.
- **Uploads** are read with a size limit, never served back as files, parsed with
  a safe YAML loader that refuses aliases (expansion bombs), and limited in
  nesting depth and size. External `$ref`s are never fetched.
- **Concurrency.** The database allows only one active run per project, and the
  analysis cap is re-checked inside the writing transaction.

Limitations you should know about:

- There are no user accounts. Anyone who can reach the web app can use it and
  run tests against the allowed hosts. Keep it on `127.0.0.1` or behind your own
  authentication, and set `SESSION_HTTPS_ONLY=true` behind HTTPS.
- `ALLOW_PRIVATE_NETWORK_TARGETS=true` opens your whole private network (still
  limited to the allowlisted hosts and ports). Use it only for local testing.
- DNS resolution uses the operating system resolver, which has no timeout of its
  own.
- Secrets shorter than 4 characters are masked by header and parameter name but
  not searched for inside free text. Redaction cannot recognise a secret the API
  returns in an unrelated, innocuous-looking field.
- The regular-expression rules are conservative heuristics, not a proof; some
  legitimate patterns with many quantifiers are refused.
- The AI analysis sees only redacted, truncated data and can be wrong; it is
  advisory.

## Supported API specifications

- OpenAPI **3.0.x** and **3.1.x**, JSON or YAML, UTF-8, up to `MAX_UPLOAD_SIZE_MB`.
- Swagger / OpenAPI 2.0 is rejected with a message; convert it to OpenAPI 3 first
  (for example with the Swagger Editor or `swagger2openapi`).
- Only local references (`#/components/...`) are resolved; references to other
  files or URLs are rejected and nothing is fetched.
- Circular references are shown as links instead of being expanded; very large
  or deeply nested schemas are truncated with a warning.
- YAML anchors are allowed but aliases (`*name`) are not. Documents may nest at
  most 64 levels and contain at most 200,000 values.
- Validation is structural (versions, required fields, paths, operations,
  parameters, path templates, status codes, request bodies, references), not a
  full meta-schema validation.
- Authentication schemes the engine can apply: HTTP bearer, API key (header or
  query) and HTTP Basic. OAuth2/OpenID flows are not performed; use a bearer
  token you obtained separately.
- `matches_response_schema` supports common JSON Schema keywords (types and
  `nullable`, `enum`/`const`, properties, `required`, `additionalProperties`,
  `items`, `allOf`/`anyOf`/`oneOf`, numeric, length and item bounds, patterns);
  `format`, `if/then/else` and `$dynamicRef` are ignored.

## Known limitations

- Generation jobs and runs execute in background threads of the web process, not
  an external queue. Runs cannot be cancelled from the UI; a restart marks
  unfinished work as failed and keeps what was recorded.
- One run per project at a time.
- Failure analysis runs inside the web request (up to `ANALYSIS_TIMEOUT_SECONDS`);
  there is no run-level summary of failure patterns yet.
- The quality of generated tests depends on the specification and the model;
  review every test before approving it. The automated tests use a fake AI, so
  they verify the pipeline and its safeguards, not real model output.
- Tests keep the specification revision they were generated or edited against;
  a later revision that removes an endpoint leaves its tests in place (they are
  skipped when run).
- The pass-rate trend is a list of the last ten completed runs, not a chart.
