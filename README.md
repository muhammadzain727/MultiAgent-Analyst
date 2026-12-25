# MultiAgent Analyst

**Version 03** is a natural-language analytics API for an ecommerce PostgreSQL
database. Ask a business question through FastAPI, review its written answer,
and optionally receive an interactive chart report.

The live request uses HTTP REST endpoints, not WebSockets, and coordinates two
AI agents:

1. **Analyst Agent** interprets the question, requests clarification when
   needed, creates a structured analysis plan, writes the report, and proposes
   chart specifications.
2. **Database Agent** turns the plan into a PostgreSQL query and verifies that
   the returned results answer the plan. The MCP server validates and executes
   the query in a read-only transaction.

The MCP server exposes database tools to the Database Agent. It is a tool
provider, not a third agent. Result verification is a bounded Database Agent
step.

## Project aim and intended users

The aim is to help online stores and businesses selling products connect their
existing ecommerce data and ask useful business questions in plain language.
They should be able to explore sales, revenue, units sold, product and category
performance, and trends, then use the resulting evidence to make better
informed business decisions. The system is intended for analytics; it does not
operate the storefront or create/update orders.

Today, the application connects to a PostgreSQL database containing ecommerce
data. It is not yet a plug-and-play connector for arbitrary ecommerce websites
or platforms. Each source needs a suitable database connection or integration,
schema mapping, and business definitions. Analysis quality also depends on
source data quality and on testing the metrics and reports against that
business's rules.

## Features

- Structured analysis plans: metric, business definition, dimensions, filters,
  date range, time grain, assumptions, and unresolved ambiguities.
- Focused clarification before querying when ambiguity could materially change
  an answer.
- Shared business definitions and approved join paths for both agents.
- PostgreSQL schema discovery with a database-specific local metadata cache.
- SQL validation, read-only execution, one correction for an execution failure,
  and one bounded repair when query results do not answer the plan.
- Result-grounded written reports and optional concise, detailed, or text-only
  report formats.
- Up to four validated Plotly charts in a self-contained HTML report.
- Redis short-term conversation state and optional per-user PostgreSQL memory.
- Swagger API documentation at `/docs`.

## Architecture

### Agents and runtime components

The FastAPI workflow coordinates the live request. The Analyst Agent does not
generate SQL. The Database Agent receives the structured plan and uses the
FastMCP client to call schema and query tools.

#### Analyst Agent

The Analyst Agent:

- Interprets the user's request and checks for ambiguities that could change
  the result.
- Uses conversation history, retrieved memories, and the shared business
  catalog to produce a structured plan or a clarification question.
- Writes the final explanation from the returned columns and rows.
- For chart-enabled output, proposes chart specifications using columns in the
  actual results.
- When `user_id` is supplied, proposes a small set of durable memory summaries
  after completing the request.

It does not generate or execute SQL.

#### Database Agent

The Database Agent:

- Requests schema metadata and business definitions through the MCP tools.
- Generates one PostgreSQL `SELECT` from the structured analysis plan.
- Corrects one query execution failure.
- Verifies the executed query and returned results against the plan. It can
  request one bounded semantic repair; repeated mismatch becomes an explicit
  error.

The verifier is part of the Database Agent workflow and is not a third agent.

#### MCP server and client

The FastMCP client starts the MCP server as a local stdio subprocess when a
database tool is needed. The server provides `get_database_schema`, `run_sql`,
and a small read-only `get_products` demo tool. It is a tool provider, not an
AI agent or a separate public HTTP API.

```mermaid
flowchart LR
    U[User / Swagger] -->|HTTP POST /ask| API["FastAPI router"]
    API --> WF["Analytics workflow"]
    API <-->|messages and pending state| R[(Redis)]
    API <-->|optional memories by user_id| L[(Agent-memory PostgreSQL)]

    WF -->|question, history, memory, catalog| A[Analyst Agent]
    A -->|clarification or structured plan| WF
    WF -->|clarification response| U
    WF -->|analysis plan| D[Database Agent]

    D <-->|tool calls| C[FastMCP client]
    C <-->|local stdio subprocess| M[MCP server]
    M <-->|metadata cache| S[(Schema cache)]
    M -->|cache miss or refresh| P[(Analytics PostgreSQL)]
    M -->|validated read-only SELECT| P
    P -->|columns and rows| M
    M --> D

    D -->|verified results| WF
    WF -->|results and report format| A
    A -->|written report and chart specs| WF
    WF -->|optional HTML| H["reports/*.html"]
    WF -->|JSON response and optional chart_url| U
    H -->|GET /charts/{chart_name}| U
    A -->|validated memory candidates| WF
    WF -->|save accepted memories| L
```

### Request lifecycle

1. **Startup:** FastAPI checks Redis and the separate agent-memory PostgreSQL
   database. The memory database must already exist and be at the latest
   Alembic revision. The analytics database is contacted when the MCP server
   reads schema metadata or executes a query.
2. **Create or resume a conversation:** A request without `conversation_id`
   starts a conversation and receives a generated ID. A follow-up uses the
   same ID and loads its pending state and recent messages from Redis.
3. **Load context:** Recent messages are provided to the Analyst Agent. If
   `user_id` is supplied, the workflow also retrieves saved long-term memories.
4. **Plan:** The Analyst Agent combines the question, context, and business
   catalog into an `AnalysisPlan`. If an ambiguity could change the answer, it
   asks a focused question and pauses before any analytics query.
5. **Select report format:** A report request with no specified format pauses
   and offers concise with one chart, detailed with multiple charts, or
   text-only. No database query runs while waiting for this choice.
6. **Read schema:** The Database Agent requests schema metadata and business
   definitions from the MCP server. A valid cache may be reused; a cache miss,
   expiry, or refresh causes PostgreSQL metadata to be read.
7. **Generate and validate SQL:** The Database Agent proposes one PostgreSQL
   `SELECT`. The MCP server parses it, rejects non-`SELECT` or multiple
   statements, checks table references against the schema, then executes it in
   a read-only transaction.
8. **Repair and verify:** A failed query can receive one SQL correction. After
   execution, the Database Agent checks whether the query and returned rows
   answer the plan. One semantic repair is permitted; a second mismatch returns
   an explicit error.
9. **Write and visualize:** The Analyst Agent writes a report from the actual
   result columns and rows. For chart-enabled output, it proposes chart
   specifications using those columns; the app validates the specifications
   before rendering.
10. **Save memory and respond:** If `user_id` is present, accepted memory
    summaries are saved separately from the Redis transcript. The API returns
    the report, results, conversation ID, memory status, and `chart_url` when
    HTML rendering succeeds.

### Business catalog

The shared catalog is maintained in
[`domain/business_catalog.py`](domain/business_catalog.py). It defines metric
meaning, date-field meaning, and approved join paths. Schema discovery alone
does not define what a business term means.

| Term | Current definition |
| --- | --- |
| Revenue | Sum `order_items.line_revenue` as stored. Shipping is not added and refunds are not subtracted unless requested. |
| Units sold | Sum `order_items.quantity`; this is units ordered, not net units after returns. |
| Order count | Count distinct `orders.order_id`; statuses are not excluded unless requested. |
| Active customer | Not defined. The Analyst should ask what activity and time window qualify. |

| Date field | Meaning |
| --- | --- |
| `orders.order_date` | When the order was placed. |
| `customers.registration_date` | When the customer registered. |
| `returns.return_date` | When the return was recorded. |
| `expenses.expense_date` | Expense transaction date. |
| `expenses.expense_month` | Expense reporting month. |
| `monthly_targets.target_month` | Target month. |
| `inventory_movements.movement_date` | When stock changed. |
| `products.launch_date` | Product launch date. |
| `reviews.review_date` | When the review was submitted. |

Approved join paths currently include:

```text
orders.customer_id = customers.customer_id
order_items.order_id = orders.order_id
order_items.product_id = products.product_id
order_items.sku_id = product_variants.sku_id
product_variants.product_id = products.product_id
returns.order_item_id = order_items.order_item_id
monthly_targets.product_id = products.product_id
inventory_movements.sku_id = product_variants.sku_id
reviews.customer_id = customers.customer_id
reviews.product_id = products.product_id
reviews.sku_id = product_variants.sku_id
reviews.order_item_id = order_items.order_item_id
```

These definitions describe the current ecommerce schema; they must be adapted
for a database with different business rules.

## Reports and charts

The response always contains a written `report` for a completed analytics
question. An HTML report is created only when the request asks for a chart or a
chart-enabled report format.

| Format | Output |
| --- | --- |
| Concise | Short written summary and one chart. |
| Detailed | Detailed written report and up to four relevant charts. |
| Text-only | Written report; chart planning and HTML rendering are skipped. |

When a user asks for a report but does not choose a format, the API asks them to
select one before querying the database. Explicit requests such as “a detailed
report with multiple charts” select that format directly. Ordinary questions
without chart/report intent return written text and do not create an HTML file.

Chart specifications can use only result columns. The application validates
that chart axes exist, x/y columns differ, values are numeric, and any color
column is valid. Supported chart types are bar, line, and pie. A successful
report is saved as `reports/chart_<conversation_id>.html` and served from
`GET /charts/{chart_name}`. Open the response's `chart_url` to view it.

Chart planning or validation can fail even when the written report succeeds.
In that case, the response contains a written report and a chart-generation
note, but no `chart_url` is returned.

### Sample outputs

These screenshots show example outputs from the `screenshots/` folder.

![Monthly revenue by product category](screenshots/Screenshot%202026-12-25%20221526.png)

![Revenue trends by product category](screenshots/Screenshot%202026-12-25%20221548.png)

![Revenue by product category](screenshots/Screenshot%202026-12-25%20221603.png)

## Conversation and memory

Conversation state and long-term memories are separate:

- **Redis** stores recent user/assistant messages, pending clarifications or
  report-format choices, and an expiring active-session index.
- **Agent-memory PostgreSQL** stores selected preference, fact, and experience
  summaries associated with a `user_id`.

```mermaid
flowchart LR
    U[User request] --> API[FastAPI workflow]
    subgraph Redis["Redis: short-term context"]
        MSG[Recent messages]
        PEND[Pending analysis or report-format choice]
        IDX[Expiring active-session index]
    end
    API <-->|append and load| MSG
    API <-->|save and resume| PEND
    API -->|update when user_id exists| IDX
    API -->|retrieve up to 20| PG[(Agent-memory PostgreSQL)]
    PG -->|memory context| API
    API --> A[Analyst Agent]
    A -->|after answer: memory candidates| API
    API -->|validate, deduplicate, and save| PG
    API -->|save final report| MSG
```

### Redis short-term memory

- Message key: `agent-memory:v2:session:<conversation_id>:messages`.
- Context key: `agent-memory:v2:session:<conversation_id>:context`.
- Per-user active-session index:
  `agent-memory:v2:user:<sha256(user_id)>:active-sessions`.
- `REDIS_TTL` defaults to 86,400 seconds (24 hours); `REDIS_MAX_MESSAGES`
  defaults to 20 messages per conversation.
- Pending state is cleared after a completed answer. An expired or missing
  conversation ID cannot be resumed.

Redis supports short-term conversation continuity; it is not the long-term
memory store. Use the same `conversation_id` for clarifications and follow-up
questions in one conversation. Omit it to start a new conversation.

### PostgreSQL long-term memory

The memory database is configured separately from the analytics database and
managed by Alembic. It contains:

- `agent_memory_users`: one row per `user_id`.
- `agent_memories`: validated memory type, summary, importance, source
  conversation ID, timestamps, and optional structured details.

The main fields in `agent_memories` are:

| Field | Purpose |
| --- | --- |
| `id` | Unique memory identifier. |
| `user_id` | Memory owner; cascades when that user row is deleted. |
| `memory_type` | `preference`, `fact`, or `experience`. |
| `content` / `content_hash` | Human-readable summary and normalized deduplication key. |
| `importance` | Integer from 1 to 5. |
| `source_conversation_id` | Conversation that produced the candidate. |
| `details` | Optional structured metadata stored as JSONB in PostgreSQL. |
| `created_at` / `updated_at` | Creation and most recent update times. |

The schema enforces one row per user, memory type, and normalized content hash.
Deleting a user row cascades to that user's memory rows.

The Analyst Agent may propose up to ten candidates after an answer. The
persistence layer accepts only `preference`, `fact`, and `experience` entries,
validates their length and importance, deduplicates normalized content, and
caps storage at `AGENT_MEMORY_MAX_PER_USER` (default 500). It receives the
question, clarifications, and report for extraction; raw result rows are not
saved as long-term memories.

Up to 20 memories are retrieved for a user, ordered by importance and update
time rather than relevance to the current question. Memory is skipped when no
`user_id` is supplied. The API does not currently provide memory listing,
correction, or deletion endpoints.

## API usage

### Start a new question

Send a request to `POST /ask`. The `conversation_id` is optional on the first
request; the server generates one. `user_id` is optional and enables
cross-conversation memory.

`question` must contain non-whitespace text. A supplied `conversation_id` must
be 32 lowercase hexadecimal characters; `user_id` may contain 1-128
characters.

```json
{
  "question": "Which products sold the most last month?",
  "user_id": "customer-42"
}
```

“Sold the most” may need clarification because it could mean units or revenue.
The API can return:

```json
{
  "status": "needs_clarification",
  "conversation_id": "copy-the-generated-id",
  "question": "By units sold or by revenue?"
}
```

Reply to `/ask` with the same `conversation_id`:

```json
{
  "question": "By units sold",
  "conversation_id": "copy-the-generated-id",
  "user_id": "customer-42"
}
```

Keep the same ID for the entire conversation. If the conversation has expired
or the supplied `user_id` does not match the session owner, the API returns
HTTP 404.

### Request a multi-chart report

```json
{
  "question": "Prepare a detailed report with multiple charts showing total sales revenue by month and by product category for the last 6 months. Include a short summary.",
  "user_id": "customer-42"
}
```

The word `report` requests a report; `detailed` and `multiple charts` select
the multi-chart format. If no format is stated, the API asks the user to choose:

```text
1. Concise written summary with one chart
2. Detailed written report with multiple relevant charts
3. Text-only report, no charts
```

Submit the chosen option (`1`, `2`, or `3`) with the same `conversation_id`.
The system may first ask a business clarification; answer that before selecting
the report format.

### Answer response

```json
{
  "status": "answered",
  "conversation_id": "the-same-id",
  "report": "Written analysis based on the returned rows.",
  "results": {
    "columns": ["product_category", "total_revenue"],
    "rows": [
      {"product_category": "Jeans", "total_revenue": 1234.5}
    ]
  },
  "chart_url": "http://127.0.0.1:8000/charts/chart_<id>.html",
  "long_term_memory_status": "saved"
}
```

`chart_url` is omitted when no HTML report is requested or when chart rendering
does not succeed. `long_term_memory_status` is `saved`, `no_new_memories`,
`disabled` (no `user_id`), or `unavailable`.

### Data sent to the model

Database credentials are read by the app from its environment and are not
included in model prompts or `/ask` requests. The Database Agent receives
schema metadata, the business catalog, and the analysis plan. The Analyst
Agent receives the returned result rows to write the report. If `user_id` is
provided, the memory-extraction step receives the question, clarifications,
and report; accepted summaries are stored, not raw query rows. Schema cache
files contain metadata only.

### API errors

| Status | Meaning |
| --- | --- |
| 404 | Unknown or expired `conversation_id`, user/session mismatch, or missing chart file. |
| 422 | Invalid request, such as a blank question or malformed conversation ID. |
| 502 | Analyst, Database Agent, query, or report-generation failure. |
| 503 | Redis or long-term memory retrieval is unavailable. |

Optional memory extraction/save failures do not discard an otherwise completed
answer; check `long_term_memory_status`.

## Schema discovery and query safety

The MCP server reads PostgreSQL `information_schema` metadata: schemas, tables,
columns, types, nullability, primary keys, and declared foreign keys. It
combines this structural metadata with the shared business catalog. The cache
fingerprint is based on the analytics database driver, host, port, database
name, and username. The password is excluded.

- Cache files are named `database_schema_<fingerprint>.json` in the project
  root.
- A cache entry is checked for its format, source database, structure, and
  24-hour age. Invalid, stale, or missing entries are rebuilt. Metadata can
  also be refreshed by the MCP schema tool.
- Cache files contain schema metadata, not credentials or table rows.
- SQL is parsed as PostgreSQL, must be one `SELECT`, and may reference only
  tables present in discovered schema metadata.
- Queries run in a read-only transaction and return at most 500 rows.
- The response currently has no truncation flag, so a result at the limit does
  not indicate whether additional rows were omitted.

These checks reduce query risk but do not prove that an LLM-generated query is
business-correct. The Database Agent's result-verification step compares the
query and result shape/values with the analysis plan and allows one bounded
repair.

## Project structure

```text
app/
  main.py                         FastAPI application and router registration
  api/
    router.py                     POST /ask and GET /charts/{chart_name}
    schemas.py                    Request and response models
  core/
    lifespan.py                   Redis and memory database lifecycle
  services/
    analytics_workflow.py         Request orchestration
  utils/
    report_files.py               Report paths and filename validation
analytics_ai/
  agents/
    analyst_agent.py              Plans, reports, chart specs, memory candidates
    database_agent.py             SQL generation and result verification
  memory/
    redis_memory.py               Short-term conversation state
    postgres_memory.py            Long-term memory
  states/
    agentstate_schema.py          Legacy typed workflow state
  workflows/
    routing.py                    Bounded result-repair routing
    legacy_workflow.py            Legacy workflow compatibility code
domain/
  business_catalog.py             Ecommerce metric/date/join definitions
integrations/
  mcp/
    client.py                     FastMCP stdio client
    ecommerce_server.py           Schema discovery and read-only SQL tools
database/
  connection.py                   Analytics PostgreSQL connection
migrations/
  env.py                           Alembic environment
  versions/                        Agent-memory database migrations
tests/                              Workflow, database, chart, cache, and migration tests
screenshots/                        Sample report screenshots
reports/                            Generated HTML reports (not committed)
data_Genrator/                      Separate sample database generator
main.py                             Compatibility ASGI entry point
docker-compose.yml                  Local Redis service
requirements.txt                    Python dependencies
```

## Configuration

Python 3.10 or newer, PostgreSQL, Redis, and an OpenAI API key are required.
The application uses two PostgreSQL databases: one for analytics and one for
agent memory. Create both databases before running migrations or starting the
API. The included Docker Compose file starts Redis only.

Create a private `.env` file in the project root. Use either database URL
setting or its component settings:

```dotenv
OPENAI_API_KEY=replace-with-your-key
OPENAI_MODEL=gpt-4o-mini
DATABASE_URL=postgresql+psycopg2://readonly:password@localhost:5432/myfashionhub
AGENT_MEMORY_DATABASE_URL=postgresql+psycopg2://memory_user:password@localhost:5432/agent_memory_db
REDIS_URL=redis://localhost:6379/0
```

Reserved characters in URL usernames or passwords must be URL-encoded. Keep
credentials in the local environment; do not include them in `/ask` requests,
screenshots, or source control.

| Setting | Purpose / default |
| --- | --- |
| `OPENAI_API_KEY` | Required key for the agents' model calls. |
| `OPENAI_MODEL` | Model name; defaults to `gpt-4o-mini`. |
| `DATABASE_URL` | Analytics PostgreSQL URL; alternatively set all `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`. |
| `AGENT_MEMORY_DATABASE_URL` | Memory PostgreSQL URL; alternatively set all `AGENT_MEMORY_DB_HOST`, `AGENT_MEMORY_DB_PORT`, `AGENT_MEMORY_DB_NAME`, `AGENT_MEMORY_DB_USER`, `AGENT_MEMORY_DB_PASSWORD`. |
| `REDIS_URL` | Redis URL; defaults to `redis://localhost:6379/0`. |
| `REDIS_TTL` | Session/index lifetime in seconds; defaults to `86400`. |
| `REDIS_MAX_MESSAGES` | Recent messages kept per conversation; defaults to `20`. |
| `AGENT_MEMORY_MAX_PER_USER` | Memory cap per user; defaults to `500`. |
| `AGENT_MEMORY_DB_POOL_SIZE` | Memory database pool size; defaults to `5`. |
| `AGENT_MEMORY_DB_MAX_OVERFLOW` | Extra memory database connections; defaults to `10`. |
| `AGENT_MEMORY_DB_POOL_TIMEOUT` | Connection checkout timeout in seconds; defaults to `30`. |
| `AGENT_MEMORY_DB_POOL_RECYCLE` | Connection recycling interval in seconds; defaults to `1800`. |

The memory database must be reachable and migrated before FastAPI starts.
`alembic upgrade head` creates or updates the memory tables; it does not create
the PostgreSQL database itself.

## Install and run (PowerShell)

From the project root:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
docker compose up -d redis
alembic upgrade head
python -m uvicorn app.main:app --reload
```

Then open:

- Swagger UI: <http://127.0.0.1:8000/docs>
- OpenAPI JSON: <http://127.0.0.1:8000/openapi.json>

The FastAPI app starts the MCP server on demand through the local stdio client;
normally, no separate MCP terminal is needed. To run that tool server by itself
for development:

```powershell
python -m integrations.mcp.ecommerce_server
```

Run the test suite from the project root:

```powershell
python -m unittest discover -s tests
```

## Technology stack

| Technology | Role |
| --- | --- |
| FastAPI / Pydantic | REST API, validation, and request/response schemas. |
| LangChain / OpenAI | Structured analysis, SQL proposals, result verification, reports, and chart planning. |
| FastMCP | Local tool interface between the Database Agent and database tools. |
| SQLAlchemy / psycopg2 | PostgreSQL connections and read-only query execution. |
| SQLGlot | PostgreSQL SQL parsing and table-reference validation. |
| Redis | Expiring conversation messages and pending workflow state. |
| Alembic | Versioned migrations for the agent-memory database. |
| Plotly | Interactive charts embedded in report HTML. |

## Current limitations

- The business catalog and tested join paths are specific to the current
  PostgreSQL ecommerce database. Schema discovery is dynamic, but a different
  business domain needs its own definitions and join guidance.
- The API has no authentication or authorization. `user_id` is caller-supplied
  and is not verified as an identity.
- `report` is plain text. Detailed mode asks the model for sections such as
  summary, findings, and caveats, but the response does not enforce
  machine-readable sections.
- Result rows are limited to 500 with no explicit truncation signal.
- Chart generation is optional and depends on the planner returning valid
  specifications. A written report may succeed without an HTML chart report.
- Long-term memory retrieval uses importance and update time, not relevance to
  the current question. Users cannot list, correct, or delete memories through
  the API.
- No dedicated analytics-quality evaluation set currently checks expected
  metrics, filters, clarification behavior, and report interpretations.
- The Analyst Agent receives query-result rows to write the report. Review
  data-sharing requirements before using sensitive information.
- Schema cache contents may be out of date until expiry or refresh.

## Production launch checklist

Before exposing the service to real users or business data, complete the
controls that match the deployment environment:

### Identity and access

- Add authentication and authorization. Derive the memory owner from the
  authenticated principal instead of trusting a caller-supplied `user_id`.
- Enforce tenant boundaries for database connections, schema metadata, query
  results, Redis sessions, reports, and long-term memories.
- Use HTTPS and restrict access to the API and generated report URLs.

### Database and query controls

- Use a dedicated least-privilege analytics account and a separate
  least-privilege memory-database account.
- Keep read-only transactions, and add statement timeouts, query-cost and
  concurrency limits, schema/table allow-lists, and auditable query records.
- Treat SQL parsing and table-name checks as guardrails, not as proof that a
  query is safe or semantically correct.
- Add pagination or export for large result sets, and return an explicit
  truncation indicator when a result limit is reached.

### Privacy and memory governance

- Define what data may be sent to the configured model provider. Add
  redaction or minimization for sensitive columns when required.
- Document retention and consent rules for conversation content, generated
  reports, and long-term memories.
- Add memory review, correction, deletion, and export actions, with ownership
  enforced by authenticated identity.
- Avoid logging credentials, full prompts, or raw result rows.

### Reliability and operations

- Store secrets in the deployment environment or a secrets manager; do not
  package `.env` credentials into images or source control.
- Add health/readiness checks, structured logs, metrics, tracing, alerts,
  request and model-call timeouts, rate limits, and cancellation handling.
- Back up the agent-memory database and Redis data where required; test restore
  procedures and migration rollback/recovery.
- Pin and regularly review dependencies. Run linting, type checks, automated
  tests, and dependency/security scans in CI.
- Validate configuration at startup and test failure behavior for unavailable
  Redis, either PostgreSQL database, and the model provider.

### Correctness and evaluation

- Build a versioned evaluation set with expected metrics, definitions,
  filters, date ranges, clarification behavior, SQL/result checks, and report
  claims.
- Include edge cases such as empty results, nulls, returns/refunds, duplicate
  joins, timezone boundaries, and row-limit truncation.
- Compare generated report claims with returned rows and preserve provenance
  such as metric definition, query, filters, and source data.
- Add integration tests against the actual PostgreSQL and Redis services, in
  addition to the existing unit and workflow tests.

## Future multi-agent architecture

The current two-agent design is a reasonable starting point. There is no
minimum number of agents required for deployment; adding agents does not by
itself improve safety or quality. The next useful split, if independent result
checking is needed, is a dedicated **Result Verification Agent**, bringing the
core workflow to three agents.

**Recommendation:** Add no agent solely to meet a target count. Keep the
existing two-agent system until the production controls and evaluations are in
place. If evaluations show that result checking needs a separate role, add one
Result Verification Agent (three total). Add a fourth Report and Chart Agent
only if complex reporting measurably benefits from separating it.

```mermaid
flowchart LR
    U[User] --> API[Authenticated API and orchestrator]
    API --> P["1. Analyst / Planner"]
    P -->|typed plan| Q["2. Database Agent"]
    Q -->|SQL proposal| G["Deterministic SQL policy and tool"]
    G --> DB[(Analytics database)]
    DB -->|bounded result| V["3. Result Verification Agent"]
    V -->|one bounded repair request| Q
    V -->|standard-format request: verified evidence| P
    P -->|standard written report| API
    V -.->|optional complex-report request| R["4. Report and Chart Agent"]
    R -->|structured report and validated chart specs| API
    API --> U
    API <--> MEM[(Memory service and stores)]
    EVAL[Offline evaluation suite] -.-> P
    EVAL -.-> Q
    EVAL -.-> V
    EVAL -.-> R
```

### Recommended agent responsibilities

| Role | Responsibility | Guardrail |
| --- | --- | --- |
| Analyst / Planner | Resolve ambiguity, produce the plan, and write the standard report from verified evidence. | No SQL generation or database access. |
| Database Agent | Produce a query proposal from the plan, schema, and catalog. | Query execution only through deterministic validation and read-only tools. |
| Result Verification Agent | Independently compare the plan, SQL, result columns, and values. | Accept or reject with specific issues; permit at most one repair cycle. |
| Report and Chart Agent (optional) | For complex report requests, turn verified evidence into audience-specific sections and chart specifications. | Use only verified result values and exact result columns; validate output before rendering. |

Use the first three roles only if independent result verification provides
measurable value in the evaluation set. Keep report writing and chart planning
in the Analyst Agent for standard requests; route complex report formats to a
fourth agent only if evaluation shows a benefit. Memory retrieval and
persistence should remain a bounded service unless they later require their
own specialized reasoning.

The orchestrator should own a finite state machine, not an open-ended agent
conversation. Define typed input/output contracts, tool permissions, attempt
limits, timeouts, and token/cost budgets for each step. Keep database policy,
authorization, SQL execution, chart validation, and memory ownership in
deterministic application code rather than delegating those controls to an
LLM.

## Possible project extensions

- **Business semantics:** Add versioned metric definitions, synonyms, date
  rules, and approved joins per business domain and data source.
- **Additional databases:** Introduce a database adapter per supported engine,
  dialect-aware SQL validation, schema mapping, and a reviewed business
  catalog. Schema discovery alone is not enough to make an unknown database
  analytically compatible.
- **Evidence-backed reports:** Return structured sections for summaries,
  findings, caveats, metric definitions, SQL, and supporting row/value
  references.
- **Richer analysis:** Add evaluated cohort, retention, forecasting,
  segmentation, anomaly, and target-versus-actual workflows where the schema
  supports them.
- **Reports and delivery:** Add saved report history, CSV/PDF exports,
  scheduled reports, and interactive filters after access control and retention
  rules are defined.
- **Memory quality:** Retrieve memories by relevance as well as importance and
  recency, and let users inspect and correct them.
- **Evaluation-driven changes:** Use the analytics evaluation suite to decide
  when a new agent, database connector, or report mode improves correctness
  enough to justify its latency and operating cost.
