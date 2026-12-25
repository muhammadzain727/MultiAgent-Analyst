# MultiAgent Analyst

**Version 03 MVP** - Ask ecommerce data questions in plain language and receive
a written analysis with optional interactive charts.

The app is a FastAPI REST API. It uses two AI agents: the Analyst plans and
explains the analysis; the Database Agent creates and verifies a read-only
PostgreSQL query. It uses HTTP, not WebSockets.

## MVP features

- Structured analysis plans, business definitions, and clarifications for
  ambiguous questions.
- Schema-aware SQL generation, read-only query execution, and bounded result
  verification.
- Written answers and optional reports with up to four validated Plotly charts.
- Redis conversation context and optional per-user long-term memory in a
  separate PostgreSQL database.
- Swagger UI at `/docs`.

Charts are generated only for chart-enabled reports. A successful HTML report
is saved under `reports/` and its URL is returned as `chart_url`. Chart
generation can fail while the written report still succeeds.

## Sample outputs

The screenshots below are example charts produced by the app.

![Monthly revenue by product category](screenshots/Screenshot%202026-12-25%20221526.png)

![Revenue trends by product category](screenshots/Screenshot%202026-12-25%20221548.png)

![Revenue by product category](screenshots/Screenshot%202026-12-25%20221603.png)

## Architecture

```mermaid
flowchart LR
    U[User / Swagger] -->|HTTP| API[FastAPI]
    API --> ANA[Analyst Agent]
    ANA -->|structured plan| DBAG[Database Agent]
    DBAG --> MCP[MCP tools]
    MCP -->|read-only SQL| PG[(Ecommerce PostgreSQL)]
    DBAG -->|verified results| ANA
    ANA -->|report and chart specs| API
    API <--> REDIS[(Redis conversation state)]
    API <--> MEM[(Agent-memory PostgreSQL)]
    API -->|optional HTML| REPORTS[Plotly report]
```

The MCP server provides database schema and query tools; it is not an agent.
Result verification is a bounded step in the Database Agent workflow, not a
third agent. Business definitions in `domain/business_catalog.py` are currently
specific to the ecommerce schema.

## Run locally

### Requirements

- Python 3.10+
- Docker (for the included Redis service)
- An OpenAI API key
- An ecommerce PostgreSQL database
- A separate PostgreSQL database for agent memory

Create both PostgreSQL databases, then add a private `.env` file in the project
root. Configure `OPENAI_API_KEY`, `REDIS_URL`, `DATABASE_URL` for the analytics
database, and `AGENT_MEMORY_DATABASE_URL` for the memory database. Alternatively,
use the corresponding `DB_*` and `AGENT_MEMORY_DB_*` settings. Never commit or
paste real credentials.

### PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
docker compose up -d redis
alembic upgrade head
python -m uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/docs> and use **POST `/ask`**. Alembic applies the
agent-memory schema; the PostgreSQL databases must already exist.

## Try a report

Send this to `POST /ask`:

```json
{
  "question": "Prepare a detailed report with multiple charts showing total sales revenue by month and by product category for the last 6 months. Include a short summary.",
  "user_id": "demo-user"
}
```

For a new conversation, omit `conversation_id`. The response provides one; use
that same ID for clarifications and follow-up questions in the conversation.
The answer contains a written `report`, query `results`, and `chart_url` when an
HTML report was created. Open `chart_url` to view it.

## Tests

```powershell
python -m unittest discover -s tests
```

## MVP boundaries

- Designed for the current PostgreSQL ecommerce schema, not arbitrary
  databases.
- No API authentication; keep it on a trusted local network.
- Query results are limited to 500 rows. The API does not yet provide a
  truncation flag.
- Result rows are sent to the configured LLM provider to write the report.
- Long-term memory is optional and keyed by `user_id`; that ID is not verified
  authentication.
- Chart output depends on the chart planner returning valid specifications.
