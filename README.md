# ApiForge

An AI-assisted API testing platform. Upload an OpenAPI specification, generate
test scenarios with Claude, execute them against your API with a deterministic
engine, and review the results in a web dashboard.

**Current status: Phase 2** (foundation, project management and OpenAPI import).
AI test generation, test execution and failure analysis arrive in later phases.

## Technology stack

- Python 3.10+, FastAPI, Jinja2 templates, plain CSS (no frontend framework)
- SQLite with SQLAlchemy 2 and Alembic migrations
- `cryptography` (Fernet) for encrypting stored API credentials
- PyYAML (safe loading of YAML specifications)
- HTTPX (execution engine, from Phase 4) and the Anthropic Claude API (from Phase 3)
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
| `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | Claude access (Phase 3+) |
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

Migrations: `0001` initial schema, `0002` specification revisions and metadata.

Tables: `projects`, `project_secrets`, `api_specifications`, `test_cases`,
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
  schemas/             Pydantic form validation and read models
  services/
    project_service.py        Project CRUD, counts, dashboard statistics
    secrets_service.py        The only code that reads/writes credentials
    openapi_loader.py         Safe JSON/YAML loading (no aliases, depth/size limits)
    openapi_parser.py         OpenAPI 3.0/3.1 validation, $ref resolution, normalized model
    specification_service.py  Import, revisions and project-scoped lookups
    explorer.py               Grouping, filtering and schema labels for the explorer
  routers/             Thin HTTP handlers (dashboard, projects, specifications)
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
