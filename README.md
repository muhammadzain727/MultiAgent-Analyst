# MultiAgent Analyst

**Version 02 — Version 01 question answering plus Redis short-term memory and
PostgreSQL long-term agent memory.**

Ask a business question in plain language. The Analyst Agent clarifies important
ambiguities, the Database Agent turns the clarified request into SQL using the
database schema, and the Analyst Agent summarizes the returned data. Try it from
FastAPI's interactive Swagger UI.

> **Prototype notice:** Version 02 is intended for local development and
> experimentation. It has no API authentication. Use only on a trusted local
> machine until the production-readiness work below is complete.

## What Version 02 can do

- Accept a natural-language question at `POST /ask`.
- Ask a focused follow-up before database access when an ambiguity could change
  the result. For example, “sold the most” can mean highest units or highest
  revenue.
- Resume the pending question with a `conversation_id`, preserving the original
  date range and chart request.
- Read PostgreSQL schema metadata: schemas, tables, columns, data types,
  nullability, primary keys, and declared foreign-key relationships.
- Cache schema metadata locally in a database-specific
  `database_schema_<fingerprint>.json` file; no table rows are copied into the
  cache.
- Generate one SQL query from the clarified data request and cached schema.
- Reject SQL that does not parse as PostgreSQL, is not a single `SELECT`, or
  references a table outside the cached schema.
- Execute the query in a read-only PostgreSQL transaction, with a maximum of
  500 returned rows.
- Retry a failed query once with a corrected SQL proposal, then return an API
  error if it still fails.
- Return result column names and rows, including successful empty results, and
  a short report based on those results.
- Generate a bar chart when a chart is requested, or a line/pie chart when
  requested and supported by the returned data. The chart is served from the
  API at a `chart_url`.
- Expose the endpoints and request/response shapes through Swagger at
  `/docs`.
- Keep recent messages, clarification state, and active-session indexes in
  Redis with a configurable TTL and per-session message limit.
- Retrieve a bounded set of persistent user preferences, facts, and useful past
  experiences from PostgreSQL for the Analyst Agent.
- Extract a small set of durable memories after an answered request and
  de-duplicate them per user.
- Keep each user's long-term memories separate using a stable `user_id`.

The source PostgreSQL credentials and the separate agent-memory PostgreSQL
credentials stay on the machine running the app; do not send either in Swagger
requests. Schema and SQL prompts contain metadata and the user's request, not
database credentials. Query result rows are provided to the Analyst Agent so
it can write the report. When `user_id` is supplied, the question and generated
report are also sent to the Analyst Agent's memory-extraction prompt; only
accepted memory summaries are persisted, not raw query-result rows.

## Architecture

The API coordinates **two AI agents**. The MCP server is a tool provider, not a
third agent. The FastMCP client starts the project MCP server as a local stdio
subprocess when it needs a tool.

```mermaid
flowchart LR
    U[User / Swagger] -->|POST /ask| API[FastAPI coordinator]
    API --> R[(Redis short-term memory)]
    API --> L[(PostgreSQL long-term memory)]
    API --> A[Analyst Agent]
    A -->|needs clarification| API
    API -->|question and conversation_id| U
    U -->|clarification and conversation_id| API
    API --> A
    A -->|clear data request| D[Database Agent]
    D -->|FastMCP client / stdio| M[MCP server]
    M -->|read schema metadata| C[(per-database schema cache)]
    M -->|read-only SELECT| P[(PostgreSQL)]
    P --> M
    M --> D
    D --> A
    A -->|report and optional chart| API
    API -->|JSON response and optional chart_url| U
    L -->|user preferences, facts, experiences| A
```

### Request lifecycle

1. Send a question to `POST /ask` without a `conversation_id`.
2. The Analyst Agent identifies whether a material ambiguity needs clarification.
   If so, FastAPI stores the original question, follow-up, and chart preference
   in Redis with a TTL and returns `status: "needs_clarification"`. No analytics
   database tools are called at this stage.
3. Send the clarification to the same endpoint with the returned
   `conversation_id`. An unknown or expired ID receives HTTP 404.
4. Redis restores the session context and recent messages. If a `user_id` was
   supplied, FastAPI retrieves up to 20 of that user's long-term memories from
   PostgreSQL, ordered by importance and most recent update. The Analyst Agent
   combines the original question and clarification into a clear data request.
5. The MCP server reuses a valid local schema cache, or reads PostgreSQL
   `information_schema` and saves a new cache. It does not scan table contents
   to infer the schema.
6. The Database Agent generates SQL from the data request and schema. The MCP
   server validates the query, runs it in a read-only transaction, and returns
   `columns` and `rows`.
7. If SQL execution fails, the Database Agent makes at most one correction
   attempt. A second failure becomes an error response.
8. The Analyst Agent writes a short report grounded in the results. If a chart
   was requested and the returned rows include a usable category and numeric
   value, it renders a PNG in `reports/` and returns a URL for it.
9. Redis stores the recent user/assistant messages and refreshes the session
   TTL. For requests with a `user_id`, the Analyst Agent extracts durable
   memory candidates from the question and report; PostgreSQL validates,
   de-duplicates, and upserts accepted memories.

## Agent memory architecture

Version 02 uses Redis for temporary conversation state and a separate
PostgreSQL database for selected, durable user memories. The two stores have
different purposes: Redis keeps conversation continuity; PostgreSQL keeps
small facts that may help in future conversations.

### Short-term memory: Redis

Redis stores:

- Recent user and assistant messages for each `conversation_id`.
- Session context, including the original question and any pending
  clarification.
- An expiring index of active conversations for a `user_id`.

Each message list is limited to `REDIS_MAX_MESSAGES` (default `20`). Session
messages, context, and active-session indexes expire after `REDIS_TTL` seconds
(default `86400`, or 24 hours). This is a bounded working context, not a
permanent transcript. Redis data can be lost when it expires or if Redis is
restarted without persistence configured.

### Long-term memory: PostgreSQL

Long-term memory uses the database configured by `AGENT_MEMORY_DB_*` or
`AGENT_MEMORY_DATABASE_URL`, separate from the analytics database. The database
itself must exist before FastAPI starts. Run Alembic migrations before starting
FastAPI to create or update these tables:

#### `agent_memory_users`

One row is created for a user when a valid long-term memory is saved.

| Column | PostgreSQL type | Purpose |
| --- | --- | --- |
| `user_id` | `VARCHAR(128)`, primary key | Stable user identifier supplied with `/ask`. |
| `created_at` | `TIMESTAMPTZ` | When the user row was created. |
| `updated_at` | `TIMESTAMPTZ` | When a memory was last saved for this user. |

#### `agent_memories`

One row represents one saved preference, fact, or experience.

| Column | PostgreSQL type | Purpose |
| --- | --- | --- |
| `id` | `UUID`, primary key | Unique memory row ID. |
| `user_id` | `VARCHAR(128)`, foreign key | Owner; references `agent_memory_users.user_id` and cascades on user deletion. |
| `memory_type` | `VARCHAR(20)` | One of `preference`, `fact`, or `experience`. |
| `content` | `TEXT` | The memory summary. |
| `content_hash` | `VARCHAR(64)` | Normalized content hash used for de-duplication. |
| `importance` | `INTEGER`, default `3` | Importance score, restricted to `1`–`5`. |
| `source_conversation_id` | `VARCHAR(64)`, nullable | Conversation that produced the memory. |
| `details` | `JSONB`, default `{}` | Optional structured metadata. |
| `created_at` | `TIMESTAMPTZ` | When the memory was first saved. |
| `updated_at` | `TIMESTAMPTZ` | When the memory was last updated. |

`memory_type` is restricted to `preference`, `fact`, or `experience`;
`importance` is from 1 to 5. A unique constraint on user, type, and normalized
content hash prevents duplicate memories of the same type for a user. Indexes
support lookups by user/type/update time, user/importance, and JSONB details.
Memories per user are capped by `AGENT_MEMORY_MAX_PER_USER` (default `500`),
keeping the highest-importance and most recently updated entries.

### How the stores work together

1. A request is recorded in Redis. If clarification is needed, Redis retains
   the original request and pending clarification until it expires.
2. With a stable `user_id`, FastAPI loads up to 20 saved memories from
   PostgreSQL and supplies them to the Analyst Agent. Without a `user_id`,
   long-term memory is skipped.
3. After an answer is produced, the Analyst Agent may extract durable memory
   candidates from the question, clarifications, and report. The app validates
   candidates, removes duplicates, and upserts accepted memories in PostgreSQL.
4. The complete conversation and raw query-result rows are not copied into
   long-term memory. Redis retains only its bounded, expiring message window.

Use the same `user_id` across requests to associate memories with that user.
In this prototype, `user_id` is not authenticated, so it must not be treated as
secure identity or used as-is in a public deployment.

## Project layout

```text
main.py                         FastAPI app, /ask workflow, chart endpoint
agents/
  analyst_agent.py              Clarification, request interpretation, report, charts
  database_agent.py              Schema-aware SQL generation and one retry
database/
  connection.py                 Server-side PostgreSQL configuration/engine
mcp_servers/
  client.py                      FastMCP stdio client used by the Database Agent
  ecommerce_server.py            FastMCP schema and read-only query tools
graph/
  workfow.py                     Compatibility import of the FastAPI app
database_schema_<fingerprint>.json Per-database schema cache (not committed)
reports/chart_<id>.png           Generated chart output (not committed)
memory/
  redis_memory.py                TTL-bound messages, context, active sessions
  postgres_memory.py             Long-term memory schema and data access
migrations/
  env.py                         Alembic database configuration
  versions/                      Versioned agent-memory schema migrations
alembic.ini                      Alembic project configuration
docker-compose.yml               Local Redis service
```

## Requirements

- Python 3.10 or newer (use the Python/Conda environment where this project's
  dependencies are installed).
- A reachable PostgreSQL database and a database account with read-only
  permissions. The app also starts PostgreSQL transactions in read-only mode.
- An OpenAI API key for the agents' language-model calls.
- Redis for short-term conversation memory.
- A separate PostgreSQL database for long-term agent memory. Alembic migrations
  create and update its tables before FastAPI starts.

The MCP server reads configuration from its process environment or the
project's `.env` file. Configure **either** `DATABASE_URL` **or** all of:

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY` | Required API key used by both agents |
| `OPENAI_MODEL` | Optional model name; defaults to `gpt-4o-mini` |
| `DATABASE_URL` | Optional SQLAlchemy PostgreSQL connection URL |
| `DB_HOST` | PostgreSQL host (required if `DATABASE_URL` is unset) |
| `DB_PORT` | PostgreSQL port (required if `DATABASE_URL` is unset) |
| `DB_NAME` | Database name (required if `DATABASE_URL` is unset) |
| `DB_USER` | Read-only database username (required if `DATABASE_URL` is unset) |
| `DB_PASSWORD` | Database password (required if `DATABASE_URL` is unset) |
| `REDIS_URL` | Redis connection URL; defaults to `redis://localhost:6379/0` |
| `REDIS_TTL` | Short-term memory/session TTL in seconds; defaults to `86400` |
| `REDIS_MAX_MESSAGES` | Recent messages retained per session; defaults to `20` |
| `AGENT_MEMORY_DATABASE_URL` | Optional SQLAlchemy URL for the memory database |
| `AGENT_MEMORY_DB_HOST` | Memory PostgreSQL host (required if URL is unset) |
| `AGENT_MEMORY_DB_PORT` | Memory PostgreSQL port (required if URL is unset) |
| `AGENT_MEMORY_DB_NAME` | Memory database name (required if URL is unset) |
| `AGENT_MEMORY_DB_USER` | Memory database user (required if URL is unset) |
| `AGENT_MEMORY_DB_PASSWORD` | Memory database password (required if URL is unset) |
| `AGENT_MEMORY_DB_POOL_SIZE` | Persistent DB pool size; defaults to `5` |
| `AGENT_MEMORY_DB_MAX_OVERFLOW` | Extra connections allowed; defaults to `10` |
| `AGENT_MEMORY_DB_POOL_TIMEOUT` | Pool checkout timeout in seconds; defaults to `30` |
| `AGENT_MEMORY_DB_POOL_RECYCLE` | Connection recycling interval; defaults to `1800` |
| `AGENT_MEMORY_MAX_PER_USER` | Memories retained per user; defaults to `500` |

Keep `.env` private; it is ignored by Git. Never paste secrets into Swagger,
commit them, or include them in prompts or screenshots.

Example `.env` (replace the placeholders locally; do not commit real values):

```dotenv
OPENAI_API_KEY=replace-with-your-key
OPENAI_MODEL=gpt-4o-mini
DB_HOST=localhost
DB_PORT=5432
DB_NAME=myfashionhub
DB_USER=analytics_readonly
DB_PASSWORD=replace-with-your-password
REDIS_URL=redis://localhost:6379/0
REDIS_TTL=86400
REDIS_MAX_MESSAGES=20
AGENT_MEMORY_DB_HOST=localhost
AGENT_MEMORY_DB_PORT=5432
AGENT_MEMORY_DB_NAME=agent_memory_db
AGENT_MEMORY_DB_USER=agent_memory_app
AGENT_MEMORY_DB_PASSWORD=replace-with-your-memory-db-password
```

The existing database generator has additional `DB_*` variables, but they are
not needed to run the API itself.

## Install and run

### PowerShell / VS Code terminal

From the project root:

```powershell
conda activate hubenv
python -m pip install -r requirements.txt
docker compose up -d redis
alembic upgrade head
python -m uvicorn main:app --reload
```

Create the agent-memory PostgreSQL database once in PostgreSQL/pgAdmin; the app
and Alembic do not create the database itself. The configured database must be
running and reachable before migrations. If it does not exist, connect pgAdmin's
Query Tool to the maintenance database (usually `postgres`) and create it once:

```sql
CREATE DATABASE agent_memory_db OWNER postgres;
```

Use the database owner role configured for your setup, and do not run this if
`agent_memory_db` already exists. Then run `alembic upgrade head`; it creates the
tables in a new database or adopts the existing compatible tables created by
the previous V02 startup flow without dropping their data. It stops with an
error if only part of the schema exists or the existing tables are incompatible.
FastAPI startup only checks the PostgreSQL connection and confirms that the
database is at the latest migration revision; it does not change the schema.
When PostgreSQL runs in Docker, set `AGENT_MEMORY_DB_PORT` to the
host-published port. For example, a mapping of `5433:5432` means applications
running on Windows connect through port `5433`, not the container's internal
port `5432`.

To inspect migration state:

```powershell
alembic current
alembic history
```

Back up the database before running migrations against data you need to keep.
Downgrading the initial migration drops both memory tables and their data.

If PowerShell says the Conda environment is not activated, first select the
same Conda interpreter in VS Code using **Ctrl+Shift+P → Python: Select
Interpreter**, then open a new terminal. Verify that `python` points to the
environment that has FastMCP installed:

```powershell
python -c "import sys, fastmcp; print(sys.executable); print(fastmcp.__file__)"
```

Alternatively, run Uvicorn through the environment's Python executable:

```powershell
& "C:\path\to\your\conda\envs\hubenv\python.exe" -m uvicorn main:app --reload
```

When the server is ready, open:

- Swagger UI: <http://127.0.0.1:8000/docs>
- OpenAPI JSON: <http://127.0.0.1:8000/openapi.json>

The API starts the MCP server itself on demand via FastMCP stdio. **You normally
do not need a second terminal or a separate MCP server process.**

To run the MCP server standalone for development (it communicates over stdio;
it is not a browser page or public HTTP endpoint):

```powershell
python -m mcp_servers.ecommerce_server
```

### Debug in VS Code

Select the project's Conda interpreter, set a breakpoint, then launch the
Uvicorn module with these settings:

```json
{
  "name": "Debug FastAPI",
  "type": "debugpy",
  "request": "launch",
  "module": "uvicorn",
  "args": ["main:app", "--reload"],
  "cwd": "${workspaceFolder}"
}
```

Press **F5**, send a request from `/docs`, then use **F10** (step over), **F11**
(step into), and **Shift+F11** (step out). The MCP server runs in a child
process, so a debugger may not automatically step through that process.

## Use it in Swagger

Expand **POST `/ask`**, select **Try it out**, enter the JSON, then select
**Execute**.

### Example: ask an ambiguous question and clarify it

First request:

```json
{
  "question": "Which products sold the most last month? Show me a bar chart.",
  "user_id": "customer-42"
}
```

If the metric is ambiguous, a response looks like:

```json
{
  "status": "needs_clarification",
  "conversation_id": "copy-the-generated-id",
  "question": "By units sold or by revenue?"
}
```

Copy the returned ID. Do not invent one. Submit the clarification to the same
endpoint:

```json
{
  "question": "By revenue",
  "conversation_id": "copy-the-generated-id",
  "user_id": "customer-42"
}
```

An answer has this shape:

```json
{
  "status": "answered",
  "conversation_id": "the-same-id",
  "report": "A short result-grounded report...",
  "results": {
    "columns": ["product", "revenue"],
    "rows": [
      {"product": "Example product", "revenue": 1234.5}
    ]
  },
  "chart_url": "http://127.0.0.1:8000/charts/chart_<id>.png",
  "long_term_memory_status": "saved"
}
```

Open `chart_url` in the browser to view the generated chart. The chart request
is optional; without one, the app returns a text report and does not create a
chart. Supplying the same stable `user_id` on future conversations enables
cross-session memory. A `user_id` is an identifier, not authentication; do not
use arbitrary client-provided IDs for users on a public deployment.

### Example: a direct question without a chart

```json
{
  "question": "How many products are currently in the catalog?",
  "user_id": "customer-42"
}
```

If no clarification is needed, the app goes directly to the database workflow.
An empty result is a successful query and is reported as “No rows matched the
request.”

### Error behavior

- **404** — unknown or expired `conversation_id`, or missing chart.
- **422** — invalid request body (for example, blank question).
- **503** — Redis or long-term memory storage is unavailable.
- **502** — agent, model, database, or MCP operation failed.

Database error details are intentionally reduced to safe categories rather
than returning raw PostgreSQL exception text that might disclose environment
details.

## Schema and data handling

- Cache location: a `database_schema_<fingerprint>.json` file in the project
  root. The fingerprint is derived from the PostgreSQL driver, host, port,
  database, and username; the password is excluded.
- Cache files contain a format version, source fingerprint, and UTC generation
  time. A cache is reused only for its matching connection and for up to 24
  hours; the next schema request reloads metadata after it expires.
- The cache contains schema metadata only: no sampled or full table rows and no
  database URL/password.
- A missing, expired, malformed, or mismatched cache is ignored and rebuilt
  from the currently configured PostgreSQL database. The MCP schema tool also
  accepts `refresh: true` to force a refresh.
- The previous unkeyed `database_schema.json` cache is ignored; the next schema
  request builds a cache for the configured database.
- Cache file structure:

  ```json
  {
    "cache_version": 1,
    "source_fingerprint": "<sha256>",
    "generated_at": "<UTC timestamp>",
    "dialect": "postgresql",
    "tables": [
      {
        "schema": "public",
        "name": "orders",
        "columns": [
          {
            "name": "order_id",
            "type": "integer",
            "nullable": false,
            "primary_key": true
          }
        ],
        "foreign_keys": []
      }
    ]
  }
  ```
- Query results are limited to 500 rows by the MCP server. The report agent
  receives the returned rows to produce the explanation.
- Recent messages, pending clarification context, and active-session indexes
  are stored in Redis and expire after `REDIS_TTL` seconds. Messages are capped
  at `REDIS_MAX_MESSAGES` per session.
- Long-term preferences, facts, and experiences are stored in the separate
  agent-memory PostgreSQL database. The `agent_memories` table has user/type,
  importance, updated-time, and JSONB indexes; normalized content hashes prevent
  duplicate memories per user and type. Each user is capped at
  `AGENT_MEMORY_MAX_PER_USER`, retaining the most important and recently updated
  entries.
- Long-term memory is enabled only when the request includes a stable
  `user_id`. The ID is not verified against an authentication system in this
  prototype.
- A response includes `long_term_memory_status`: `saved`,
  `no_new_memories`, `disabled` (no `user_id`), or `unavailable` (memory
  extraction/save failed after the report was generated).
- Redis and PostgreSQL are required dependencies in V02. If either is
  unreachable or the database is not at the latest Alembic revision, FastAPI
  startup fails with a sanitized configuration error. Run `alembic upgrade head`
  before starting FastAPI.
- Charts are generated as local PNG files under `reports/` and served through
  `GET /charts/{chart_name}`.

## Version 02 boundaries

Version 02 is a working starting point, not a general-purpose autonomous
database analyst or a production memory platform:

- PostgreSQL only. No SQLite/MySQL/SQL Server support.
- No API authentication, authorization, or verified identity. A caller could
  impersonate another `user_id`; keep the service local/trusted.
- Redis stores only a bounded recent-message window and session context, not a
  durable transcript. Expired/restarted Redis data cannot be recovered unless
  Redis persistence is configured.
- The LLM decides which memories are useful; extraction can omit, misclassify,
  or paraphrase information. The API reports memory-save status but does not
  yet provide memory review/edit/delete endpoints.
- Long-term retrieval is a bounded per-user importance/recency lookup, not
  semantic/vector search. The schema can be extended with embeddings or a
  dedicated retrieval index later.
- Memory tables are managed by Alembic migrations. The initial migration
  adopts compatible tables from the previous automatic-creation version; it
  rejects partial or incompatible existing schemas rather than silently
  modifying them.
- One pending clarification is supported per conversation. Redis stores recent
  messages, not a complete durable chat history.
- SQL correctness depends on the model, schema quality, and user request.
  Read-only transactions and validation reduce risk but do not replace a
  least-privilege database role or a production SQL policy.
- Schema metadata can be stale until the cache is refreshed. Views, unusual
  PostgreSQL extensions, and advanced schema semantics have not been
  specifically validated.
- Chart generation selects a usable category and numeric result column from
  the returned rows; it does not yet support user-selected axes, styling, or
  interactive charts.
- Result data is sent to the configured LLM provider when generating a report.
  Review privacy, retention, and provider policies before using sensitive data.
- Focused Alembic migration tests cover a fresh database, adoption of compatible
  pre-existing tables, and startup refusing to create an unmigrated schema.

## Production-readiness backlog

Before deploying beyond a trusted local prototype:

1. Add authentication, authorization, tenant isolation, and secure secret
   management; restrict network exposure and configure HTTPS.
2. Require and verify a dedicated least-privilege PostgreSQL role. Add strict
   SQL allow-listing/policy checks, statement timeouts, resource limits, and
   audit logs.
3. Use a dedicated least-privilege memory-database role; back up and monitor
   long-term memory.
4. Add memory review, correction, export, and deletion controls; define
   consent, retention, user ownership, and recovery behavior.
5. Add semantic retrieval (embeddings/vector index) only when measured scale
   or relevance requires it, with tenant-aware filtering and evaluation.
6. Add schema-cache versioning, refresh controls/TTL, schema scoping, and
   stale-cache handling.
7. Add request limits, rate limiting, concurrency controls, cancellation,
   pagination or export for larger results, and response-size limits.
8. Add structured logging, metrics, tracing, health checks, and operational
   alerts without logging credentials or sensitive result rows.
9. Expand automated tests beyond the current focused migration and request-flow
   coverage to include MCP, security, and PostgreSQL/Redis integration failures.
10. Review data privacy and LLM-provider settings; decide whether results may be
   sent to the model or whether redaction/on-premises inference is required.
11. Pin and regularly update dependencies; add deployment configuration,
   environment validation, backup/recovery, and documented operational
   procedures.

## Current validation

Focused tests passed for the clarification/resume and direct-answer request
flows, plus Alembic migration on fresh and compatible existing schemas using
temporary SQLite databases. Runtime Python modules compile successfully. These
checks do not replace integration tests against PostgreSQL and Redis. Verify
`alembic upgrade head`, API startup, and memory retrieval with the configured
services. External LLM memory extraction should also be verified with the
operator's own model key and settings.