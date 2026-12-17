import json
import os
import re
from pathlib import Path
from typing import Literal

import matplotlib
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI
from pydantic import BaseModel, Field

matplotlib.use("Agg")
import matplotlib.pyplot as plt

load_dotenv()

model = ChatOpenAI(
    model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
    api_key=os.getenv("OPENAI_API_KEY"),
    temperature=0,
)

ChartType = Literal["none", "bar", "line", "pie"]


class AnalysisPlan(BaseModel):
    needs_clarification: bool = Field(
        description="Whether an ambiguity would materially change the answer"
    )
    clarification_question: str = Field(
        description="One concise question, or an empty string when clarification is unnecessary"
    )
    data_request: str = Field(
        description="A clear, actionable request for the database agent"
    )


class ClarifiedRequest(BaseModel):
    data_request: str = Field(
        description="The original request rewritten with the user's clarification"
    )


class ReportOutput(BaseModel):
    report: str = Field(description="A concise report supported only by the returned rows")


def requested_chart_type(question: str) -> ChartType:
    lowered = question.casefold()
    if not re.search(r"\b(chart|plot|graph|visuali[sz](?:e|ation))\b", lowered):
        return "none"
    if re.search(r"\b(line|trend)\b", lowered):
        return "line"
    if re.search(r"\b(pie|donut)\b", lowered):
        return "pie"
    return "bar"


async def interpret_question(question: str) -> AnalysisPlan:
    lowered = question.casefold()
    metric_is_explicit = re.search(
        r"\b(revenue|sales value|sales amount|units?|quantit(?:y|ies)|items?)\b",
        lowered,
    )
    if re.search(r"\bsold\s+the\s+most\b", lowered) and not metric_is_explicit:
        return AnalysisPlan(
            needs_clarification=True,
            clarification_question="By units sold or by revenue?",
            data_request="",
        )

    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You are the Analyst Agent for a PostgreSQL data analyst. "
                "Determine whether the question has an ambiguity that would materially "
                "change the database answer. Ask exactly one focused follow-up only "
                "when needed. Otherwise provide a clear database request that preserves "
                "the user's metric, time range, filters, and requested grouping. Do not "
                "write SQL. Chart intent is tracked separately.",
            ),
            ("human", "User question:\n{question}"),
        ]
    )
    chain = prompt | model.with_structured_output(AnalysisPlan)
    plan = await chain.ainvoke({"question": question})
    if plan.needs_clarification and not plan.clarification_question.strip():
        raise ValueError("The Analyst Agent returned an empty clarification question.")
    if not plan.needs_clarification and not plan.data_request.strip():
        raise ValueError("The Analyst Agent returned an empty data request.")
    return plan


async def resolve_clarification(
    original_question: str,
    pending_question: str,
    clarification: str,
) -> str:
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You are the Analyst Agent. Rewrite the original database request "
                "using the user's clarification. Preserve every original date range, "
                "filter, grouping, and chart intent. Do not add assumptions or write SQL. "
                "Return a concise, actionable data request.",
            ),
            (
                "human",
                "Original question:\n{original_question}\n\n"
                "Clarification asked:\n{pending_question}\n\n"
                "User's answer:\n{clarification}",
            ),
        ]
    )
    chain = prompt | model.with_structured_output(ClarifiedRequest)
    result = await chain.ainvoke(
        {
            "original_question": original_question,
            "pending_question": pending_question,
            "clarification": clarification,
        }
    )
    if not result.data_request.strip():
        raise ValueError("The Analyst Agent returned an empty clarified data request.")
    return result.data_request.strip()


async def write_report(
    original_question: str,
    clarifications: list[dict[str, str]],
    columns: list[str],
    rows: list[dict],
) -> str:
    if not rows:
        return f"No rows matched the request: {original_question}"

    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "You are the Analyst Agent. Write a short, plain-text report using "
                "only the supplied query results. Explain the main finding and relevant "
                "context. Do not invent totals, causes, or recommendations unsupported "
                "by these rows. State when the result set is limited.",
            ),
            (
                "human",
                "Original question:\n{original_question}\n\n"
                "Clarifications:\n{clarifications}\n\n"
                "Result columns:\n{columns}\n\n"
                "Result rows (JSON):\n{rows}",
            ),
        ]
    )
    chain = prompt | model.with_structured_output(ReportOutput)
    result = await chain.ainvoke(
        {
            "original_question": original_question,
            "clarifications": json.dumps(clarifications, ensure_ascii=False),
            "columns": json.dumps(columns, ensure_ascii=False),
            "rows": json.dumps(rows, ensure_ascii=False, default=str),
        }
    )
    if not result.report.strip():
        raise ValueError("The Analyst Agent returned an empty report.")
    return result.report.strip()


def render_chart(
    columns: list[str],
    rows: list[dict],
    chart_type: ChartType,
    output_path: Path,
    title: str,
) -> bool:
    if chart_type == "none" or not rows:
        return False

    numeric_columns = [
        column
        for column in columns
        if any(
            isinstance(row.get(column), (int, float))
            and not isinstance(row.get(column), bool)
            for row in rows
        )
    ]
    category_columns = [
        column
        for column in columns
        if column not in numeric_columns
        and any(row.get(column) is not None for row in rows)
    ]
    if not numeric_columns or not category_columns:
        return False

    category_column = category_columns[0]
    value_column = numeric_columns[0]
    categories = [str(row.get(category_column, "")) for row in rows]
    values = [float(row.get(value_column) or 0) for row in rows]

    figure, axis = plt.subplots(figsize=(10, 5))
    if chart_type == "pie":
        positive_values = [
            (category, value)
            for category, value in zip(categories, values)
            if value > 0
        ][:10]
        if not positive_values:
            plt.close(figure)
            return False
        axis.pie(
            [value for _, value in positive_values],
            labels=[category for category, _ in positive_values],
            autopct="%1.1f%%",
        )
    elif chart_type == "line":
        axis.plot(categories, values, marker="o")
        axis.set_ylabel(value_column)
        axis.tick_params(axis="x", labelrotation=35)
    else:
        axis.bar(categories, values)
        axis.set_ylabel(value_column)
        axis.tick_params(axis="x", labelrotation=35)

    axis.set_title(title)
    figure.tight_layout()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(output_path, format="png", dpi=140)
    plt.close(figure)
    return True
