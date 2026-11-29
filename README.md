# ApiForge

An AI-assisted API testing platform. Upload an OpenAPI specification, generate
test scenarios with Claude, execute them against your API with a deterministic
engine, and review the results in a web dashboard.

**Current status: Phase 5** (foundation, project management, OpenAPI import, AI
test generation with review, the deterministic execution engine, the results
dashboard with run history, result inspection and optional AI failure analysis).
Phase 6 covers end-to-end integration, a security review and final polish.

## Technology stack

- Python 3.10+, FastAPI, Jinja2 templates, plain CSS (no frontend framework)
- SQLite with SQLAlchemy 2 and Alembic migrations
- `cryptography` (Fernet) for encrypting stored API credentials
- PyYAML (safe loading of YAML specifications)
- Anthropic Claude API (official `anthropic` SDK) for test generation
- HTTPX (execution engine, with connection pinning and manual redirects)
- pytest

## Getting started

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Fill in `.env`:

```bash
# Session/CSRF signing key
python -c "import secrets; print(secrets.token_urlsafe(32))"
# Credential encryption key
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Create the database, then start the app:

```bash
alembic upgrade head
uvicorn app.main:create_app --factory --reload
```

Open http://127.0.0.1:8000.

### Creating a project

1. Click **New project**.
2. Enter a name, an optional description and the API's **base URL** (for example `https://api.example.com/v1`).
3. Choose the authentication type (none, bearer token, API key in a header or query parameter, or basic auth) and enter the credential.
4. Save. You can edit or delete the project from its detail page.

Only add APIs that you own or are explicitly authorized to test.

### Uploading an OpenAPI specification

1. Open the project and click **Upload specification** (or **Upload new revision**).
2. Choose a `.json`, `.yaml` or `.yml` file (up to `MAX_UPLOAD_SIZE_MB`).
   A sample is included: `samples/petstore.yaml`.
3. The document is validated. If it is rejected, every problem found is listed.
   If it is accepted, you get a summary with info, servers, security schemes,
   warnings and the endpoints grouped by tag.
4. Click **Explore endpoints**. Each endpoint shows its merged parameters, request
   body (schema and example), responses and effective security. You can search
   and filter by HTTP method.

Each upload becomes a new **revision**; the newest one is active. Older revisions
stay viewable. Uploading a file identical to the active revision is refused.

#### Supported specifications

- OpenAPI **3.0.x** and **3.1.x**, in JSON or YAML (UTF-8).
- Swagger / OpenAPI 2.0 is rejected. Convert it to OpenAPI 3 first (for example
  with the Swagger Editor or `swagger2openapi`).
- Only **local** references (`#/components/...`) are resolved. External references
  to other files or URLs are rejected, and nothing is ever fetched.
- Circular references (for example a `Category` with a `parent: Category`) are
  shown as links instead of being expanded forever. Very large or deeply nested
  schemas are truncated, with a warning.
- YAML anchors are allowed, but aliases (`*name`) are rejected; this blocks
  "billion laughs" expansion attacks. Documents are also limited in nesting depth
  (64 levels) and size (200,000 values).
- Validation is structural (required fields, versions, paths, operations, parameters,
  path templates, status codes, request bodies, references), not a full JSON Schema
  validation of the OpenAPI meta-schema.

### Generating test cases with AI

1. Set `ANTHROPIC_API_KEY` in `.env` and restart ApiForge. Without a key everything
   else works; the generation page explains that AI is off.
2. Open a project with an uploaded specification and click **Generate with AI**.
3. Choose endpoints, categories (positive, negative, edge case) and the maximum
   number of tests per endpoint, then start the job.
4. The job page shows progress batch by batch, then how many tests were created,
   rejected (with the reason for each) and skipped as duplicates.
5. Open **Test cases** to review them: filter by status, category, endpoint or
   job, open a test to inspect, edit, approve or reject it, or approve/reject
   several at once. Only approved tests are executed.

#### How generation works

- Endpoints are sent to Claude a few at a time (`GENERATION_ENDPOINTS_PER_BATCH`),
  never the whole specification at once. Each batch is a separate request, so a
  failed batch is reported and the others continue. Progress is saved after
  every batch.
- Claude returns **data, not code**: structured JSON (structured outputs) describing
  the request and a list of declarative expectations. Nothing it returns is ever
  executed, evaluated or rendered as a template.
- Every proposed test is checked before it is stored:
  - shape and types (Pydantic), with size limits on every field;
  - the endpoint and method exist in the active specification and were part of
    the batch; every path parameter is filled, and no unknown ones are added;
  - no credentials: `Authorization`, `Cookie`, API-key/token/session-like headers
    and query parameters, the API's own apiKey parameter names, and reserved
    headers (`Host`, `Content-Length`...) are rejected. Authentication is applied
    later by the engine from the project's encrypted credentials; a test can only
    ask to be sent *without* them (to check unauthenticated access);
  - expected status codes are valid HTTP codes; conditions use a fixed vocabulary;
    regular expressions must compile and may not use nested quantifiers, repeated
    alternations such as `(a|aa)*` or back-references (they can hang a matcher);
  - requested categories and the per-endpoint and per-job limits;
  - duplicates: a fingerprint of what the test does (method, path, parameters,
    headers, body, auth flag, expected statuses, but not its name) must be new
    for the project, enforced by a unique constraint.
  A bad test is rejected on its own with a reason; it never fails the batch.
- Edits made on the review page go through exactly the same checks.

Expectation types (evaluated deterministically by the execution engine):
`json_path_exists`, `json_path_not_exists`, `json_path_equals`, `json_path_type`,
`json_path_matches`, `json_array_min_length`, `header_exists`, `body_is_json`,
`matches_response_schema`. Paths use a small JSONPath subset: `$`, `$.field`,
`$.items[0].name`.

#### What is sent to Claude

Only the selected endpoints of the active specification (paths, parameters,
schemas, examples, response definitions), security scheme names and types, and
the generation options. The project's base URL and credentials are never sent;
a test proves this. Specification text is untrusted: it is JSON-encoded inside a
delimited section with `<`, `>` and `&` escaped, and the system prompt tells the
model to treat it as data and ignore any instructions in it.

### Running tests against an API

1. Allow the API's host in `.env` and restart ApiForge. Nothing runs while
   `ALLOWED_TARGET_HOSTS` is empty:

   ```bash
   ALLOWED_TARGET_HOSTS=api.example.com          # exact host on port 80/443
   ALLOWED_TARGET_HOSTS=*.staging.example.com    # any subdomain (not the apex)
   ALLOWED_TARGET_HOSTS=api.example.com:8443     # a specific port ("host:*" = any port)
   ```

2. Open the project and click **Run tests**. The page lists every approved test
   and shows the allowlist and limits; select tests and start the run.
3. The run page refreshes itself while tests execute, then shows passed, failed,
   error and skipped counts. Filter by status and open any result to see the
   checks (expected vs actual) and the redacted request, redirects and response.
4. Past runs are listed on the project page and under **Run history**.

#### Trying it locally with the mock API

`scripts/mock_api.py` implements the sample Pet Store specification:

```bash
uvicorn scripts.mock_api:app --port 9000       # in a second terminal
```

Create a project with base URL `http://127.0.0.1:9000`, bearer token `demo-token`
(or the value of `MOCK_API_TOKEN`), upload `samples/petstore.yaml`, and set:

```bash
ALLOWED_TARGET_HOSTS=127.0.0.1:9000
ALLOW_PRIVATE_NETWORK_TARGETS=true    # loopback is blocked otherwise
```

#### How results are decided

Only the engine's code decides an outcome; AI is never consulted:

| Status | Meaning |
| --- | --- |
| `PASSED` | A response arrived and the status code and every condition held |
| `FAILED` | A response arrived but at least one check did not hold (e.g. 404 when 200 was expected, or invalid JSON when a JSON field was expected) |
| `ERROR` | No usable response: blocked target, timeout, connection failure, response larger than `MAX_RESPONSE_SIZE_BYTES`, too many redirects, or a test that is no longer valid |
| `SKIPPED` | The endpoint is no longer in the active specification, the test needs credentials that are missing or cannot be decrypted, or the test was rejected or deleted after the run started |

Each check is stored as `name / expected / actual / passed / message`. JSON paths:
`.field` matches object keys and `[n]` array items, a key whose value is `null`
exists, `json_path_equals` treats `true` and `1` as different but `1` and `1.0` as
equal, and `matches_response_schema` validates against the schema documented for
the actual status (exact, then `4XX`-style, then `default`) using a bounded subset
of JSON Schema (types including `nullable`, enum/const, properties/required/
additionalProperties, items, allOf/anyOf/oneOf, numeric, length and item bounds,
patterns). A test that expects a 3xx status is checked without following redirects.

### Dashboard and run history

The dashboard (`/`) shows totals for projects, test cases (and how many are
approved), runs (and how many are in progress), stored AI analyses, results by
status across all runs (passed, failed, errors, skipped) and the overall pass rate,
plus the ten most recent runs. Every number is a SQL aggregate over the stored
results. The pass rate is passed ÷ (passed + failed + errors); skipped tests are not
counted.

Each run row shows its outcome, lifecycle status, counts, pass rate, start and
completion times and duration. The outcome is derived from the engine's counters
only: `PASSED` (completed, at least one pass, no failures or errors), `FAILED`
(completed with failures or errors), `INCOMPLETE` (the run stopped early),
`RUNNING`, or `SKIPPED` (nothing was executed).

A project's **Run history** page (`/projects/{id}/runs`) lists its runs newest
first, 20 per page, with filters by outcome, and a small pass-rate trend for the
last ten completed runs drawn as an accessible bar list (each bar has its value
and run link as text).

### Inspecting a result

A result page shows the test outcome, timing and number of checks passed; the
check table (expected, actual, message); the request (method, URL, headers, body,
size and the redirect chain) and the response (status, headers, body, size and
time), each with **Copy** buttons and a raw HTTP view. Without JavaScript the copy
buttons are hidden and the text can be selected normally.

Results are redacted when they are stored, and redacted **again** before display:
the page is rendered from a sanitized view, never from the stored row, which
re-masks sensitive header and query names, secret-looking JSON keys,
`Bearer`/`Basic` credentials, `key=value` secrets and the project's current
credential values. A test seeds a stored result containing a live token and a
password and checks that neither reaches the page.

### AI failure analysis

On a `FAILED` or `ERROR` result, **Analyze with AI** asks Claude to explain the
failure. It is optional and on demand: running tests never involves AI, and the
result page works the same with or without it.

The answer is validated against a strict schema and stored in `ai_analyses`:

- a short **summary**;
- **likely causes**, each with a confidence (high/medium/low) and a basis:
  *evidence* (shown directly by the recorded data) or *hypothesis* (unverified);
- **confirmed evidence**: facts taken from the result;
- **possible explanations** (unverified);
- **suggested debugging steps**;
- **differences from the specification**.

All past analyses of a result are listed, newest first, with time and model.
Clicking the button again reuses the existing analysis; **Re-analyze** asks for a
fresh one, up to `ANALYSIS_MAX_PER_RESULT` (default 3) per result. `PASSED` and
`SKIPPED` results cannot be analysed, and the page says why.

#### What the analysis sends to Claude

- the test definition: name, description, category, parameters, headers (with
  credential-looking ones masked), body, expected status codes and conditions;
- the engine's verdict, every check result and the error message;
- the recorded request and response, redacted as on the result page, with bodies
  truncated (4 KB response, 2 KB request) and the project's base URL replaced by
  `{BASE_URL}`;
- the matching endpoint from the parsed OpenAPI specification (abbreviated if very
  large).

**Never sent:** stored credentials (or their Basic-auth encoding), the base URL,
`ENCRYPTION_KEY`, `SECRET_KEY` and the Anthropic API key. Every string in the prompt
is scrubbed of those values, and the request is refused outright if any of them, in
plain, URL-encoded or escaped form, could still be found in the final prompt.
Response bodies and specification text are untrusted: they are embedded as JSON in
delimited sections with `<`, `>` and `&` escaped, and the system prompt tells Claude
to treat them as data and ignore instructions inside them.

#### Why it cannot change results

The analysis has no field that can carry a status or count, and the service only
ever inserts an `ai_analyses` row. Before committing, it re-reads the result and its
run and refuses to store the analysis if the status, check results, error message
or run counters differ from what they were. Tests compare results and run counts
before and after analysis.

#### When AI is unavailable

If `ANTHROPIC_API_KEY` is not set, the result page says so and the button is
hidden. If Claude returns an API error, refuses, returns malformed or incomplete
JSON, or does not answer within `ANALYSIS_TIMEOUT_SECONDS` (default 120), a clear
message is shown, nothing is stored and the result page keeps working.

## Running the tests

```bash
python -m pytest
```

Each test builds a fresh temporary SQLite database by running the real Alembic
migrations. No external services or API keys are needed: the engine is tested with
an HTTPX mock transport and scripted DNS answers, and end-to-end against the mock
API served on `127.0.0.1` with an ephemeral port. Claude is always replaced by a
scripted fake, including for failure analysis (happy path, malformed JSON, API
errors, timeouts, refusals and the unconfigured case).

## Configuration

All configuration is read from environment variables or `.env` (`app/core/config.py`).

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy URL, default `sqlite:///./data/apiforge.db` |
| `SECRET_KEY` | Signs the session cookie (flash messages, CSRF tokens). If unset, a random key is used and sessions reset on restart. |
| `ENCRYPTION_KEY` | Fernet key for stored credentials. Required to save credentials. Changing it makes existing credentials unreadable. |
| `ANTHROPIC_API_KEY` | Enables AI test generation and failure analysis; leave empty to disable both |
| `ANTHROPIC_MODEL`, `AI_EFFORT`, `AI_MAX_TOKENS`, `AI_TIMEOUT_SECONDS` | Model (default `claude-opus-5-5`), reasoning effort (default `high`), output limit and request timeout |
| `ANALYSIS_TIMEOUT_SECONDS`, `ANALYSIS_MAX_PER_RESULT` | Wall-clock limit for one failure analysis (default 120 s) and analyses allowed per result (default 3) |
| `GENERATION_ENDPOINTS_PER_BATCH`, `GENERATION_MAX_TESTS_PER_ENDPOINT`, `GENERATION_MAX_ENDPOINTS_PER_JOB`, `GENERATION_MAX_TESTS_PER_JOB` | Generation batch size and limits |
| `REQUEST_TIMEOUT_SECONDS` | Connect/read/write/pool timeout per request (default 10). The whole exchange, including redirects, is capped at three times this |
| `MAX_RESPONSE_SIZE_BYTES` | Largest response body read per request (default 1 MiB); larger responses are an `ERROR` |
| `MAX_REDIRECTS` | Redirects followed per test (default 5), each re-validated |
| `WORKER_CONCURRENCY` | Tests executed concurrently within a run (default 2) |
| `RUN_MAX_TESTS` | Most tests in one run (default 500) |
| `ALLOWED_TARGET_HOSTS` | Comma-separated hosts the engine may call (see above). Empty disables execution; invalid entries stop startup |
| `ALLOW_PRIVATE_NETWORK_TARGETS` | Allow loopback/private/CGNAT addresses (for your own local API only) |
| `MAX_UPLOAD_SIZE_MB` | Specification upload limit |
| `SESSION_HTTPS_ONLY` | Mark the session cookie `Secure` when served over HTTPS |

## Database and migrations

The schema is managed by Alembic only; the application never calls `create_all`.

```bash
alembic upgrade head                          # create / update the schema
alembic revision --autogenerate -m "message"  # after changing models
alembic check                                 # verify models and migrations agree
```

Migrations: `0001` initial schema, `0002` specification revisions and metadata,
`0003` test generation jobs and test case provenance (signature, source revision
and job), `0004` run selection and snapshots (selected test IDs, base URL and
specification per run; test name, method and path per result, unique per run and
test case), `0005` AI analysis details (the full validated analysis as JSON) and the
model that produced it.

Tables: `projects`, `project_secrets`, `api_specifications`, `test_cases`, `test_generation_jobs`,
`test_runs`, `test_results` and `ai_analyses`, with foreign keys, `ON DELETE CASCADE`,
indexes and `CHECK` constraints on enumerated values. Deleting a project removes
everything that belongs to it. Deleting a test case keeps past results, with their
link to the test case set to NULL. A test checks that the models and migrations
stay in sync.

## Architecture

```
app/
  main.py              App factory: settings, engine, session middleware, routers, error pages
  core/
    config.py          Settings (pydantic-settings)
    database.py        Engine, session factory, Base with constraint naming convention
    security.py        Fernet SecretBox, CSRF token helpers
  models/              SQLAlchemy models (one module per entity)
  schemas/             Pydantic form validation, read models and test case schemas
  services/
    project_service.py        Project CRUD, counts, dashboard statistics (SQL aggregates)
    secrets_service.py        The only code that reads/writes credentials
    openapi_loader.py         Safe JSON/YAML loading (no aliases, depth/size limits)
    openapi_parser.py         OpenAPI 3.0/3.1 validation, $ref resolution, normalized model
    specification_service.py  Import, revisions and project-scoped lookups
    explorer.py               Grouping, filtering and schema labels for the explorer
    ai_service.py             AIProvider interface and the Anthropic implementation
    test_prompts.py           System prompt and per-batch prompt construction
    test_generator.py         Generation jobs: batching, per-test validation, duplicates, storage
    test_validation.py        Checks a test against the specification and project
    test_case_service.py      Listing, review decisions and validated edits
    network_guard.py          Allowlist, IP rules and one-time DNS resolution (SSRF protection)
    request_builder.py        Approved test -> concrete request; applies credentials at send time
    http_client.py            Pinned connections, manual redirects, size cap and deadline
    response_validator.py     Status/condition evaluation and the JSON Schema subset checker
    redaction.py              Removes secrets from stored request/response snapshots
    test_executor.py          Runs one test and classifies PASSED/FAILED/ERROR/SKIPPED
    test_runner.py            Run creation, background worker, recovery, history and trend queries
    result_view.py            Re-redacted, template-safe views of stored results
    analysis_prompts.py       Failure analysis prompt: redacted, delimited, secret-checked
    analysis_service.py       On-demand failure analysis: limits, validation, persistence
  routers/             Thin HTTP handlers (dashboard, projects, specifications, test cases, runs)
  dependencies.py      DB session, settings, project lookup
  web.py               Template rendering, flash messages, CSRF verification
  templates/, static/  Jinja2 templates and CSS
migrations/            Alembic environment and revisions
tests/                 pytest suite
samples/               Sample OpenAPI specification
scripts/mock_api.py    Local mock Pet Store API for trying the engine
```

### Specification model

An upload is parsed once and stored twice: the original text (`raw_content`) and a
normalized model (`parsed_content`). The normalized model lists every endpoint
with:

- path, method, operation id, summary, description, tags and deprecation flag;
- parameters, with path-level and operation-level parameters merged (the operation
  wins) and `$ref`s resolved;
- the request body per media type, with its schema and example;
- responses per status code, with schemas and header names;
- the effective security requirements, and whether they come from the operation,
  the document default, or nowhere.

Schemas are inlined. Each resolved reference keeps an `x-ref` marker with its
original location, and cycles are marked with `x-circular`. Later phases (test
generation and execution) read only this normalized model.

Route handlers only parse input and render output. Validation lives in Pydantic
schemas and business rules in services.

### Credentials

- Each project stores its authentication *type* and non-secret settings (header
  name, key location, username) in the `projects` table.
- Secret values (token, API key, password) are encrypted with Fernet and stored
  in `project_secrets`. Only `secrets_service` accesses that table.
- Secrets are write-only in the UI: they are never rendered, never echoed back
  after a validation error, and masked in Pydantic models (`SecretStr`). Leaving
  the field blank when editing keeps the stored value.
- Without `ENCRYPTION_KEY`, the app refuses to store credentials rather than
  storing them unencrypted.

### Security notes

- All state-changing forms require a session-bound CSRF token.
- Base URLs must be `http`/`https`, without embedded credentials, query string or fragment.
- ApiForge is a single-user tool with no login. Run it locally or behind your own
  authentication; do not expose it publicly.
- See *Execution engine security* below for how test requests are restricted.

### Execution engine security

- **Allowlist first.** Every URL the engine contacts, including each redirect hop,
  must match `ALLOWED_TARGET_HOSTS`, use `http`/`https`, carry no credentials and
  use the default port unless a port is allowed explicitly.
- **IP rules.** The host is resolved once and *every* address returned must pass:
  cloud metadata addresses (`169.254.169.254`, `fd00:ec2::254` and others),
  link-local, multicast, reserved and unspecified addresses are always blocked;
  loopback, private, CGNAT and other non-public addresses are blocked unless
  `ALLOW_PRIVATE_NETWORK_TARGETS=true`. IPv4-mapped, NAT64, 6to4 and Teredo IPv6
  forms are unwrapped before checking.
- **No DNS rebinding.** The connection is made to the exact IP that was checked:
  the URL's host is replaced by that address, while the `Host` header and TLS
  SNI/certificate verification use the real name. A second lookup can never send
  the request elsewhere.
- **Redirects** are never followed by HTTPX; the engine follows them itself (up to
  `MAX_REDIRECTS`), re-checking each location, and only re-sends credentials to the
  same scheme, host and port. Environment proxies are ignored and connections are
  not reused across requests.
- **Limits.** Per-operation timeouts, an overall deadline, a streamed response size
  cap, and `Accept-Encoding: identity` so compressed bodies cannot balloon in memory.
- **Credentials** are decrypted only when a run starts and applied when each request
  is built. Tests cannot set auth headers or credential parameters, and the
  engine's value always replaces any colliding one.
- **Redaction before storage.** Credential values (raw, URL-encoded and the derived
  Basic token), `Authorization`/`Cookie`/`Set-Cookie`/API-key headers and query
  parameters, secret-looking JSON keys and `Bearer`/`key=value` secrets in text are
  masked in stored requests, responses, redirect lists, check values and error
  messages. Stored bodies are truncated to 16 KB. HTTPX/httpcore request logging is
  silenced so URLs never reach the logs.

### Known limitations

- Generation jobs and test runs execute in background threads inside the web
  process. If the process stops, the job or run is marked failed at the next start;
  everything recorded so far is kept. There is no external queue, and runs cannot
  be cancelled from the UI yet.
- One run per project at a time. Two simultaneous start requests could both pass
  that check (there is no database lock); this only creates an extra run.
- DNS resolution uses the operating system resolver, which has no timeout of its own.
- Secrets shorter than 4 characters are masked by header and parameter name but not
  searched for inside free text.
- `matches_response_schema` covers the common JSON Schema keywords listed above;
  `format`, `$dynamicRef`, `if/then/else` and similar are ignored.
- The quality of generated tests depends on the specification. Expectations are
  limited to what the vocabulary can express, and Claude is told to assert only
  what the specification makes certain; review every test before approving it.
- Tests keep the specification revision they were generated or last edited
  against. If a later revision removes an endpoint, existing tests are not
  deleted automatically; editing such a test reports that the endpoint no
  longer exists.
- Path parameter values are stored as given (edge-case tests may use values such
  as `../x`); the engine percent-encodes them, including `/` and dot segments, so a
  value can never change the request path.
- The automated tests replace Claude with a scripted provider; they verify the
  pipeline and its safeguards, not the quality of real model output.
- Failure analysis runs inside the web request (up to `ANALYSIS_TIMEOUT_SECONDS`),
  not as a background job. If the limit is hit, the page returns with a message
  while the abandoned AI call finishes in the background and its answer is
  discarded.
- An analysis is advisory and can be wrong; it only sees the redacted, truncated
  data described above, so it cannot reason about masked values or content beyond
  the truncation limits.
- There is no run-level "failure patterns" summary yet; each result is analysed on
  its own.
- Two simultaneous analysis requests for the same result can both run; the
  per-result cap still bounds the total.
- The trend is a simple list of the last ten completed runs, not a chart.
