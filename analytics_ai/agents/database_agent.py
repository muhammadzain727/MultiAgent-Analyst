import json
import os
from typing import Any

from dotenv import load_dotenv
from fastmcp.exceptions import ToolError
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

from analytics_ai.workflows.routing import MAX_RESULT_REPAIRS, route_result_validation
from integrations.mcp.client import call_tool

load_dotenv()

MAX_CORRECTIONS = 1


class GeneratedSQL(BaseModel):
    query: str = Field(description="One PostgreSQL SELECT statement and no explanation")


class ResultVerification(BaseModel):
    answers_plan: bool = Field(
        description="Whether the query and returned rows answer the structured plan"
    )
    issues: list[str] = Field(
        default_factory=list,
        description="Specific mismatches or missing information, if any",
    )


class DatabaseAgentError(RuntimeError):
    pass


model = ChatOpenAI(
    model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    api_key=os.getenv("OPENAI_API_KEY"),
    temperature=0,
)


async def _generate_sql(
    analysis_plan: dict[str, Any],
    schema: dict[str, Any],
    previous_query: str = "",
    safe_error: str = "",
) -> str:
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You are the Database Agent. Generate one PostgreSQL SELECT query "
                "that answers the structured analysis plan using only the supplied "
                "schema and business catalog. "
                "Never generate writes, DDL, multiple statements, or SQL that accesses "
                "unknown tables. Do not include credentials or explanations. If a prior "
                "attempt failed or returned results that did not satisfy the plan, correct "
                "it using the feedback and schema. "
                "Return a query that limits results to at most 500 rows.",
            ),
            (
                "human",
                "Schema metadata:\n{schema}\n\n"
                "Business catalog:\n{business_catalog}\n\n"
                "Structured analysis plan:\n{analysis_plan}\n\n"
                "Previous query:\n{previous_query}\n\n"
                "Safe database error:\n{safe_error}",
            ),
        ]
    )
    chain = prompt | model.with_structured_output(GeneratedSQL)
    result = await chain.ainvoke(
        {
            "schema": json.dumps(schema, ensure_ascii=False),
            "business_catalog": json.dumps(
                schema["business_catalog"], ensure_ascii=False
            ),
            "analysis_plan": json.dumps(analysis_plan, ensure_ascii=False),
            "previous_query": previous_query,
            "safe_error": safe_error,
        }
    )
    if not result.query.strip():
        raise DatabaseAgentError("The Database Agent generated an empty SQL query.")
    return result.query.strip()


async def _verify_result(
    analysis_plan: dict[str, Any],
    query: str,
    result: dict[str, Any],
    business_catalog: dict[str, Any],
) -> ResultVerification:
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You verify whether a read-only SQL query and its returned result "
                "answer the structured analysis plan. Compare the metric, definition, "
                "dimensions, filters, date range and time grain to the SQL and result "
                "shape and values. Treat the plan and catalog as the requirements; do "
                "not suggest unsupported interpretations. If the result is inadequate "
                "or mismatched, return specific actionable issues. Do not write SQL.",
            ),
            (
                "human",
                "Business catalog:\n{business_catalog}\n\n"
                "Structured analysis plan:\n{analysis_plan}\n\n"
                "Executed SQL:\n{query}\n\n"
                "Result columns:\n{columns}\n\n"
                "Result rows:\n{rows}",
            ),
        ]
    )
    chain = prompt | model.with_structured_output(ResultVerification)
    return await chain.ainvoke(
        {
            "business_catalog": json.dumps(business_catalog, ensure_ascii=False),
            "analysis_plan": json.dumps(analysis_plan, ensure_ascii=False),
            "query": query,
            "columns": json.dumps(result["columns"], ensure_ascii=False),
            "rows": json.dumps(result["rows"], ensure_ascii=False, default=str),
        }
    )


async def database_agent(analysis_plan: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(analysis_plan, dict)
        or not isinstance(analysis_plan.get("data_request"), str)
        or not analysis_plan["data_request"].strip()
    ):
        raise DatabaseAgentError("The Database Agent received an invalid analysis plan.")

    try:
        schema = await call_tool("get_database_schema")
    except ToolError as error:
        raise DatabaseAgentError(str(error)) from error

    if (
        not isinstance(schema, dict)
        or not isinstance(schema.get("tables"), list)
        or not isinstance(schema.get("business_catalog"), dict)
    ):
        raise DatabaseAgentError("The MCP schema tool returned invalid schema metadata.")

    previous_query = ""
    safe_error = ""
    sql_corrections = 0
    result_repairs = 0
    max_query_attempts = MAX_CORRECTIONS + MAX_RESULT_REPAIRS + 1
    for _ in range(max_query_attempts):
        query = await _generate_sql(
            analysis_plan,
            schema,
            previous_query=previous_query,
            safe_error=safe_error,
        )
        try:
            result = await call_tool("run_sql", {"query": query})
        except ToolError as error:
            if sql_corrections >= MAX_CORRECTIONS:
                raise DatabaseAgentError(
                    "The SQL query failed after one correction attempt."
                ) from error
            sql_corrections += 1
            previous_query = query
            safe_error = str(error)
            continue

        if (
            not isinstance(result, dict)
            or not isinstance(result.get("columns"), list)
            or not isinstance(result.get("rows"), list)
        ):
            raise DatabaseAgentError("The MCP query tool returned an invalid result.")

        verification = await _verify_result(
            analysis_plan,
            query,
            result,
            schema["business_catalog"],
        )
        if not verification.answers_plan and not verification.issues:
            raise DatabaseAgentError(
                "The result verifier rejected the result without explaining why."
            )
        route = route_result_validation(
            verification.answers_plan,
            result_repairs,
        )
        if route == "accept":
            return result
        if route == "stop":
            issues = "; ".join(verification.issues)
            raise DatabaseAgentError(
                "The query ran, but its results did not answer the analysis plan: "
                f"{issues}"
            )

        result_repairs += 1
        previous_query = query
        safe_error = (
            "The query ran, but result verification found these issues: "
            + "; ".join(verification.issues)
        )

    raise DatabaseAgentError("The SQL query could not be completed.")
