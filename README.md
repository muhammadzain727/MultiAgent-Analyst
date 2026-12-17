# MultiAgent Analyst

**Version 01 — a PostgreSQL question-answering API with clarification, read-only
SQL, result-grounded reports, and optional charts.**

Ask a business question in plain language. The Analyst Agent clarifies important
ambiguities, the Database Agent turns the clarified request into SQL using the
database schema, and the Analyst Agent summarizes the returned data. Try it from
FastAPI's interactive Swagger UI.

> **Prototype notice:** Version 01 is intended for local development and
> experimentation. It has no API authentication, and its conversation state is
> in memory. Do not expose it to an untrusted network or use it as a production
> analytics service without the hardening work listed below.

## What Version 01 can do

- Accept a natural-language question at `POST /ask`.
- Ask a focused follow-up before database access when an ambiguity could change
  the result. For example, “sold the most” can mean highest units or highest
  revenue.
- Resume the pending question with a `conversation_id`, preserving the original
  date range and chart request.
- Read PostgreSQL schema metadata: schemas, tables, columns, data types,
  nullability, primary keys, and declared foreign-key relationships.
- Cache schema metadata locally in `database_schema.json`; no table rows are
  copied into the cache.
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

The database connection settings stay on the machine running the app; do not
send database credentials in Swagger requests. Schema and SQL prompts contain
metadata and the user's request, not the credentials. Query result rows are
provided to the Analyst Agent so it can write the report.

## Architecture

The API coordinates **two AI agents**. The MCP server is a tool provider, not a
third agent. The FastMCP client starts the project MCP server as a local stdio
subprocess when it needs a tool.

```mermaid
flowchart LR
    U[User / Swagger] -->|POST /ask| API[FastAPI coordinator]
    API --> A[Analyst Agent]
    A -->|needs clarification| API
    API -->|question and conversation_id| U
    U -->|clarification and conversation_id| API
    API --> A
    A -->|clear data request| D[Database Agent]
    D -->|FastMCP client / stdio| M[MCP server]
    M -->|read schema metadata| C[(database_schema.json)]
    M -->|read-only SELECT| P[(PostgreSQL)]
    P --> M
    M --> D
    D --> A
    A -->|report and optional chart| API
    API -->|JSON response and optional chart_url| U
```

### Request lifecycle

1. Send a question to `POST /ask` without a `conversation_id`.
2. The Analyst Agent identifies whether a material ambiguity needs clarification.
   If so, FastAPI stores the original question, follow-up, and chart preference
   in memory and returns `status: "needs_clarification"`. No database tools are
   called at this stage.
3. Send the clarification to the same endpoint with the returned
   `conversation_id`. An unknown or already-completed ID receives HTTP 404.
4. The Analyst Agent combines the original question and the clarification into
   a clear data request. The Database Agent asks the MCP server for its schema.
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
database_schema.json             Generated schema cache (not committed)
reports/chart_<id>.png           Generated chart output (not committed)
```

## Requirements

- Python 3.10 or newer (use the Python/Conda environment where this project's
  dependencies are installed).
- A reachable PostgreSQL database and a database account with read-only
  permissions. The app also starts PostgreSQL transactions in read-only mode.
- An OpenAI API key for the agents' language-model calls.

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
```

The existing database generator has additional `DB_*` variables, but they are
not needed to run the API itself.

## Install and run

### PowerShell / VS Code terminal

From the project root:

```powershell
conda activate hubenv
python -m pip install -r requirements.txt
python -m uvicorn main:app --reload
```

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
  "question": "Which products sold the most last month? Show me a bar chart."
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
  "conversation_id": "copy-the-generated-id"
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
  "chart_url": "http://127.0.0.1:8000/charts/chart_<id>.png"
}
```

Open `chart_url` in the browser to view the generated chart. The chart request
is optional; without one, the app returns a text report and does not create a
chart.

### Example: a direct question without a chart

```json
{
  "question": "How many products are currently in the catalog?"
}
```

If no clarification is needed, the app goes directly to the database workflow.
An empty result is a successful query and is reported as “No rows matched the
request.”

### Error behavior

- **404** — unknown or completed `conversation_id`, or missing chart.
- **422** — invalid request body (for example, blank question).
- **502** — agent, model, database, or MCP operation failed.

Database error details are intentionally reduced to safe categories rather
than returning raw PostgreSQL exception text that might disclose environment
details.

## Schema and data handling

- Cache location: `database_schema.json` in the project root.
- The cache contains schema metadata only: no sampled or full table rows and no
  database URL/password.
- A valid cache is reused. If it is missing, malformed, or invalid, the MCP
  server re-reads metadata from PostgreSQL when the next schema tool call runs.
- The cache is not automatically refreshed when database tables change. To
  force a refresh, stop the API and delete `database_schema.json`; the next
  database request recreates it.
- Query results are limited to 500 rows by the MCP server. The report agent
  receives the returned rows to produce the explanation.
- Conversation clarification state is stored in FastAPI process memory. It is
  lost on restart and is not durable chat history or agent long-term memory.
- Charts are generated as local PNG files under `reports/` and served through
  `GET /charts/{chart_name}`.

## Version 01 boundaries

Version 01 is a working starting point, not a general-purpose autonomous
database analyst:

- PostgreSQL only. No SQLite/MySQL/SQL Server support.
- No API authentication, authorization, user accounts, or multi-tenant
  isolation.
- No durable conversation store, cross-process conversation sharing, or
  persistent agent memory.
- One clarification is supported per pending request; conversations are not
  stored as full chat transcripts.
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
- No automated repository test suite is included in this Version 01 change.

## Production-readiness backlog

Before deploying beyond a trusted local prototype:

1. Add authentication, authorization, tenant isolation, and secure secret
   management; restrict network exposure and configure HTTPS.
2. Require and verify a dedicated least-privilege PostgreSQL role. Add strict
   SQL allow-listing/policy checks, statement timeouts, resource limits, and
   audit logs.
3. Replace in-memory conversation state with a durable, expiring store; define
   ownership, retention, cleanup, and recovery behavior.
4. Add schema-cache versioning, refresh controls/TTL, schema scoping, and
   migration handling.
5. Add request limits, rate limiting, concurrency controls, cancellation,
   pagination or export for larger results, and response-size limits.
6. Add structured logging, metrics, tracing, health checks, and operational
   alerts without logging credentials or sensitive result rows.
7. Add automated unit, API, MCP, security, and PostgreSQL integration tests,
   including model-output validation and failure-path coverage.
8. Review data privacy and LLM-provider settings; decide whether results may be
   sent to the model or whether redaction/on-premises inference is required.
9. Pin and regularly update dependencies; add deployment configuration,
   environment validation, backup/recovery, and documented operational
   procedures.

## Current validation

The Version 01 flow has been exercised against a configured PostgreSQL
database: schema cache creation/reuse, read-only SELECTs, empty results,
clarification/resume behavior, chart delivery, unknown conversation IDs, and a
single SQL correction attempt. Swagger/OpenAPI and Python compilation were
also checked. External LLM generation/reporting should be verified with the
operator's own model key and settings before relying on its answers.