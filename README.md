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

### Agents and runtime components

The live `POST /ask` workflow coordinates **two AI agents**:

- **Analyst Agent** interprets the user's question, asks for clarification when
  needed, detects chart intent, writes a result-grounded report, and may extract
  durable memory candidates. Its model calls return structured plans,
  clarification rewrites, reports, or memory candidates.
- **Database Agent** turns the Analyst Agent's clear data request into one
  PostgreSQL `SELECT`, using schema metadata supplied by the MCP server. It can
  make one correction attempt if query execution fails. Its model returns a
  structured SQL proposal; it does not execute SQL directly.

The **MCP server is a tool provider, not an agent**. It exposes schema and
read-only SQL tools, plus a small `get_products` demo tool. The Database Agent
uses `get_database_schema` and `run_sql`. For each tool call, the FastMCP client
starts the MCP server as a local stdio subprocess. Although `graph/` and
`states/` contain legacy workflow-related code, the running `/ask` request is
coordinated directly by `main.py`; there is no separate Requirement Agent or
Query Agent in the current request path.

At startup, FastAPI checks that Redis is reachable and that the separate
agent-memory PostgreSQL database is reachable and migrated to the current
Alembic head. The analytics database is contacted later, when the MCP server
needs schema metadata or executes a query.

```mermaid
flowchart LR
    U[User / Swagger] -->|POST /ask| API[FastAPI coordinator]
    API <-->|messages, session context| R[(Redis: short-term memory)]
    API -->|retrieve/save when user_id exists| L[(Agent-memory PostgreSQL)]
    API --> A[Analyst Agent]
    A -->|clarification or clear data request| API
    API -->|data request| D[Database Agent]
    D <-->|tool calls| C[FastMCP client]
    C <-->|local stdio subprocess| M[MCP server]
    M <-->|schema metadata| S[(Local per-database schema cache)]
    M -->|schema lookup on cache miss/refresh| P[(Analytics PostgreSQL)]
    M -->|validated read-only SELECT| P
    P -->|columns and rows| M
    M --> D
    D -->|columns and rows| A
    A -->|report text| API
    API -->|optional PNG chart| G[reports/]
    API -->|JSON response and optional chart_url| U
    L -->|up to 20 saved memories| API
```

### Detailed request: input to output

1. **Startup checks.** FastAPI pings Redis and checks connectivity and migration
   status for the agent-memory PostgreSQL database. Startup does not create
   tables automatically. The analytics database is not queried at this stage.
2. **Request validation.** The API accepts a non-empty `question`, an optional
   32-character hexadecimal `conversation_id`, and an optional `user_id`.
3. **Create or resume a conversation.**
   - For a new request, FastAPI creates a random `conversation_id`, saves the
     user message in Redis, and creates session context.
   - For a follow-up, FastAPI loads the Redis context. Missing/expired context,
     or a supplied `user_id` that conflicts with the ID already associated with
     the session, returns HTTP 404. The follow-up message is appended to Redis.
4. **Load relevant memory.** FastAPI reads recent messages and, only when
   `user_id` is present, retrieves up to 20 saved memories for that user from
   the agent-memory database. Memories are ordered by importance and update
   time. If no `user_id` is available, long-term-memory retrieval and saving
   are skipped.
5. **Interpret the question.** The Analyst Agent receives the question, recent
   messages, and retrieved memories. It returns a structured plan: either a
   focused clarification question or a clear data request. For example, an
   unspecified “sold the most” question is treated as ambiguous between units
   and revenue.
6. **Pause for human clarification when needed.** FastAPI stores the original
   question, pending clarification, chart intent, and user context in Redis,
   then returns `status: "needs_clarification"` and the `conversation_id`.
   No analytics query is run yet. The user submits the answer to `/ask` with
   that same ID; the Analyst Agent combines it with the original question and
   preserves the original filters and chart request.
7. **Detect chart intent.** The original question is checked for words such as
   `chart`, `plot`, `graph`, or `visualize`. `line`/`trend` selects a line
   chart, `pie`/`donut` selects a pie chart, and other chart requests select a
   bar chart. Without chart intent, no chart is generated.
8. **Request schema from MCP.** The Database Agent calls `get_database_schema`
   through the FastMCP client. The MCP server computes a fingerprint from the
   analytics database driver, host, port, database name, and username. It
   reuses a matching, valid local JSON cache or reads PostgreSQL
   `information_schema` for schemas, tables, columns, types, nullability,
   primary keys, and declared foreign keys. Schema cache entries expire after
   24 hours; this reads metadata, not table contents.
9. **Generate SQL.** The Database Agent sends the clear data request and schema
   metadata to its language model and requests one structured PostgreSQL
   `SELECT`. It does not ask the Analyst Agent to write SQL.
10. **Validate and execute SQL.** The MCP server parses the proposal as
    PostgreSQL SQL, requires exactly one `SELECT`, and rejects table references
    absent from the cached schema. It wraps the query with a 500-row maximum,
    runs it in a read-only PostgreSQL transaction, and converts returned values
    into JSON-compatible values. The result has `columns` and `rows`.
11. **Correct a failed query once.** If MCP reports a tool/query error, the
    Database Agent asks its language model to correct the prior SQL using the
    schema and error, then retries once. A second failure becomes an API error;
    the app does not silently return an empty success result for query errors.
12. **Write the report.** The Analyst Agent receives the original question,
    clarifications, relevant memories, result columns, and rows. It returns a
    short plain-text report grounded in those rows. If `rows` is empty, the
    app reports that no rows matched without asking the report model to invent
    an explanation. Result rows are sent to the Analyst Agent's report prompt.
13. **Render an optional chart.** When requested, the app uses the first
    non-numeric result column with a value as the category and the first
    numeric column as the chart values. It supports bar, line, and pie PNGs.
    A usable category and numeric column are required; empty or unsuitable
    results produce no chart URL. Generated images are saved under `reports/`
    and served from `/charts/{chart_name}`.
14. **Save durable memories, when enabled.** With a `user_id`, the Analyst
    Agent extracts possible durable preferences, facts, or experiences from
    the original question, clarifications, and report. The PostgreSQL memory
    layer validates and de-duplicates these candidates before saving them.
15. **Finish the conversation and respond.** FastAPI stores the assistant
    report in Redis, clears the pending clarification from the session context,
    and returns `status: "answered"`, `conversation_id`, `report`, `results`,
    `long_term_memory_status`, and `chart_url` when a chart was created.
    Invalid requests return HTTP 422, missing/expired conversations return
    HTTP 404, unavailable Redis or memory retrieval returns HTTP 503, and
    agent/query failures return HTTP 502. A failure to extract or save optional
    long-term memories is reported through `long_term_memory_status` while the
    completed answer is still returned.

## Agent memory architecture

Redis and the agent-memory PostgreSQL database are **separate stores** with
different lifetimes and responsibilities. FastAPI coordinates between them;
Redis does not automatically copy data into PostgreSQL, and PostgreSQL does not
store the Redis transcript.

```mermaid
flowchart LR
    U[User request] --> API[FastAPI]
    subgraph Redis[Redis: short-term working memory]
        RM[Recent user/assistant messages]
        RC[Conversation context and pending clarification]
        RI[Expiring active-conversation index]
    end
    API <-->|store and load messages| RM
    API <-->|create and resume session| RC
    API -->|update index when user_id exists| RI
    API -->|retrieve if user_id exists| PG[(Agent-memory PostgreSQL)]
    PG -->|up to 20 relevant memories| API
    API -->|memory context| A[Analyst Agent]
    A -->|after answer: candidate summaries| API
    API -->|validate, de-duplicate, upsert| PG
    API -->|save final assistant message| RM
```

### Short-term memory: Redis

Redis is the temporary working context for continuing a conversation. It stores:

- A message list at `agent-memory:v2:session:<conversation_id>:messages`.
  Each item contains the speaker role, message content, and timestamp. The list
  is trimmed to the newest `REDIS_MAX_MESSAGES` entries.
- Session context at
  `agent-memory:v2:session:<conversation_id>:context`. While a question is
  waiting for clarification, this includes the original question, pending
  clarification, chart type, user ID, and prior clarifications. On completion,
  pending clarification is cleared.
- An active-conversation sorted set for a user at
  `agent-memory:v2:user:<sha256(user_id)>:active-sessions`. The user ID is
  hashed in this Redis key. Expired entries are removed as the index is updated
  or read.

Each message list, context key, and active-session index expires after
`REDIS_TTL` seconds (default `86400`, or 24 hours). This makes Redis a bounded,
temporary conversation store, not the permanent transcript or the source of
long-term preferences. Redis can also lose data if it is restarted without
persistence enabled.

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

The Analyst Agent is prompted to extract at most 10 durable candidates after an
answer; it is instructed not to save credentials, secrets, sensitive personal
information, speculation, or transient facts. The persistence layer accepts
only `preference`, `fact`, and `experience` entries with non-empty content of
at most 1,000 characters and importance from 1 to 5. It normalizes whitespace,
hashes case-folded content, removes duplicates in the candidate batch, and
upserts by user/type/content hash. A duplicate can update importance and source
conversation. The per-user cap removes the lowest-ranked, oldest-updated
memories first.

### How Redis and PostgreSQL work together

1. Redis records the current conversation and keeps it available for
   clarification and follow-up requests until its TTL expires.
2. If the request has a `user_id`, FastAPI separately loads relevant
   durable memories from PostgreSQL and provides them as context to the Analyst
   Agent. Redis conversation history and PostgreSQL memories are not merged
   into one stored object.
3. After the report is written, the Analyst Agent proposes durable memory
   summaries. FastAPI passes valid candidates to PostgreSQL for validation,
   de-duplication, upsert, and per-user retention enforcement.
4. FastAPI then saves the assistant report to Redis and returns the response.
   If no `user_id` is available, PostgreSQL memory is skipped while Redis still
   supports the conversation.
5. Raw SQL result rows and the complete Redis transcript are not copied into
   long-term memory. The memory-extraction prompt sees the question,
   clarifications, and report; the report-writing prompt does see the query
   result rows.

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
- **503** — Redis is unavailable, or long-term memories could not be retrieved.
- **502** — question interpretation, report generation, or analytics query
  failed.
- A long-term memory extraction/save failure does not discard an otherwise
  completed answer; check `long_term_memory_status` in the response.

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