import json
import os
from typing import Any

from dotenv import load_dotenv
from fastmcp.exceptions import ToolError
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from mcp_servers.client import call_tool

load_dotenv()

MAX_CORRECTIONS = 1


class GeneratedSQL(BaseModel):
    query: str = Field(description="One PostgreSQL SELECT statement and no explanation")


class DatabaseAgentError(RuntimeError):
    pass


model = ChatOpenAI(
    model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    api_key=os.getenv("OPENAI_API_KEY"),
    temperature=0,
)


async def _generate_sql(
    data_request: str,
    schema: dict[str, Any],
    previous_query: str = "",
    safe_error: str = "",
) -> str:
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You are the Database Agent. Generate one PostgreSQL SELECT query "
                "that answers the data request using only the supplied schema. "
                "Never generate writes, DDL, multiple statements, or SQL that accesses "
                "unknown tables. Do not include credentials or explanations. If a prior "
                "attempt failed, correct it using the safe error category and schema. "
                "Return a query that limits results to at most 500 rows.",
            ),
            (
                "human",
                "Schema metadata:\n{schema}\n\n"
                "Data request:\n{data_request}\n\n"
                "Previous query:\n{previous_query}\n\n"
                "Safe database error:\n{safe_error}",
            ),
        ]
    )
    chain = prompt | model.with_structured_output(GeneratedSQL)
    result = await chain.ainvoke(
        {
            "schema": json.dumps(schema, ensure_ascii=False),
            "data_request": data_request,
            "previous_query": previous_query,
            "safe_error": safe_error,
        }
    )
    if not result.query.strip():
        raise DatabaseAgentError("The Database Agent generated an empty SQL query.")
    return result.query.strip()


async def database_agent(data_request: str) -> dict[str, Any]:
    try:
        schema = await call_tool("get_database_schema")
    except ToolError as error:
        raise DatabaseAgentError(str(error)) from error

    if not isinstance(schema, dict) or not isinstance(schema.get("tables"), list):
        raise DatabaseAgentError("The MCP schema tool returned invalid schema metadata.")

    previous_query = ""
    safe_error = ""
    for attempt in range(MAX_CORRECTIONS + 1):
        query = await _generate_sql(
            data_request,
            schema,
            previous_query=previous_query,
            safe_error=safe_error,
        )
        try:
            result = await call_tool("run_sql", {"query": query})
        except ToolError as error:
            if attempt == MAX_CORRECTIONS:
                raise DatabaseAgentError(
                    "The SQL query failed after one correction attempt."
                ) from error
            previous_query = query
            safe_error = str(error)
            continue

        if (
            not isinstance(result, dict)
            or not isinstance(result.get("columns"), list)
            or not isinstance(result.get("rows"), list)
        ):
            raise DatabaseAgentError("The MCP query tool returned an invalid result.")
        return result

    raise DatabaseAgentError("The SQL query could not be completed.")
