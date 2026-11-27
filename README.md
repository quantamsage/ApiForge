# ApiForge

An AI-assisted API testing platform. Upload an OpenAPI specification, generate
test scenarios with Claude, execute them against your API with a deterministic
engine, and review the results in a web dashboard.

**Current status: Phase 3** (foundation, project management, OpenAPI import and
AI test generation with review). Test execution and failure analysis arrive in
later phases.

## Technology stack

- Python 3.10+, FastAPI, Jinja2 templates, plain CSS (no frontend framework)
- SQLite with SQLAlchemy 2 and Alembic migrations
- `cryptography` (Fernet) for encrypting stored API credentials
- PyYAML (safe loading of YAML specifications)
- Anthropic Claude API (official `anthropic` SDK) for test generation
- HTTPX (execution engine, from Phase 4)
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
   several at once. Only approved tests will be executed (Phase 4).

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
    regular expressions must compile and may not nest quantifiers;
  - requested categories and the per-endpoint and per-job limits;
  - duplicates: a fingerprint of what the test does (method, path, parameters,
    headers, body, auth flag, expected statuses, but not its name) must be new
    for the project, enforced by a unique constraint.
  A bad test is rejected on its own with a reason; it never fails the batch.
- Edits made on the review page go through exactly the same checks.

Expectation types (evaluated deterministically by the Phase 4 engine):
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

## Running the tests

```bash
python -m pytest
```

Each test builds a fresh temporary SQLite database by running the real Alembic
migrations. No external services or API keys are needed.

## Configuration

All configuration is read from environment variables or `.env` (`app/core/config.py`).

| Variable | Purpose |
| --- | --- |
| `DATABASE_URL` | SQLAlchemy URL, default `sqlite:///./data/apiforge.db` |
| `SECRET_KEY` | Signs the session cookie (flash messages, CSRF tokens). If unset, a random key is used and sessions reset on restart. |
| `ENCRYPTION_KEY` | Fernet key for stored credentials. Required to save credentials. Changing it makes existing credentials unreadable. |
| `ANTHROPIC_API_KEY` | Enables AI test generation; leave empty to disable |
| `ANTHROPIC_MODEL`, `AI_EFFORT`, `AI_MAX_TOKENS`, `AI_TIMEOUT_SECONDS` | Model (default `claude-opus-5-5`), reasoning effort (default `high`), output limit and request timeout |
| `GENERATION_ENDPOINTS_PER_BATCH`, `GENERATION_MAX_TESTS_PER_ENDPOINT`, `GENERATION_MAX_ENDPOINTS_PER_JOB`, `GENERATION_MAX_TESTS_PER_JOB` | Generation batch size and limits |
| `REQUEST_TIMEOUT_SECONDS`, `MAX_RESPONSE_SIZE_BYTES` | Execution limits (Phase 4+) |
| `MAX_UPLOAD_SIZE_MB` | Specification upload limit (Phase 2+) |
| `WORKER_CONCURRENCY` | Background worker settings (Phase 4+) |
| `ALLOWED_TARGET_HOSTS`, `ALLOW_PRIVATE_NETWORK_TARGETS` | Network targets the test engine may call (enforced from Phase 4) |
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
and job).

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
    project_service.py        Project CRUD, counts, dashboard statistics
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
  routers/             Thin HTTP handlers (dashboard, projects, specifications, test cases)
  dependencies.py      DB session, settings, project lookup
  web.py               Template rendering, flash messages, CSRF verification
  templates/, static/  Jinja2 templates and CSS
migrations/            Alembic environment and revisions
tests/                 pytest suite
samples/               Sample OpenAPI specification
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
- Network-target restrictions (allowlist, private-IP/metadata blocking, redirect
  and DNS-rebinding protection) are configured now and enforced by the execution
  engine in Phase 4.

### Phase 3 limitations

- Generation runs in a background task inside the web process. If the process
  stops mid-job, the job is marked failed at the next start; tests already
  generated are kept. Phase 4 adds the dedicated worker.
- The quality of generated tests depends on the specification. Expectations are
  limited to what the vocabulary can express, and Claude is told to assert only
  what the specification makes certain; review every test before approving it.
- Tests keep the specification revision they were generated or last edited
  against. If a later revision removes an endpoint, existing tests are not
  deleted automatically; editing such a test reports that the endpoint no
  longer exists.
- Path parameter values are stored as given (edge-case tests may use values such
  as `../x`); the Phase 4 engine percent-encodes them when building URLs.
- The automated tests replace Claude with a scripted provider; they verify the
  pipeline and its safeguards, not the quality of real model output.
