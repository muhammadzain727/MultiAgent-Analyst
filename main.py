import re
import uuid
from pathlib import Path
from typing import Literal
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from langchain_core.exceptions import LangChainException
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field

from agents import analyst_agent
from agents.database_agent import DatabaseAgentError, database_agent

load_dotenv()

REPORTS_DIR = Path(__file__).resolve().parent / "reports"
CHART_PATTERN = re.compile(r"chart_[a-f0-9]{32}\.png\Z")

app = FastAPI(title="MultiAgent Analyst", version="0.1.0")
app.state.pending_clarifications = {}


class AskRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(min_length=1)
    conversation_id: str | None = None


class ClarificationResponse(BaseModel):
    status: Literal["needs_clarification"]
    conversation_id: str
    question: str


class AnswerResponse(BaseModel):
    status: Literal["answered"]
    conversation_id: str
    report: str
    results: dict
    chart_url: str | None = None


@app.post(
    "/ask",
    response_model=ClarificationResponse | AnswerResponse,
    response_model_exclude_none=True,
)
async def ask(request: Request, body: AskRequest):
    question = body.question
    pending = app.state.pending_clarifications
    conversation_id = body.conversation_id

    if conversation_id:
        stored_request = pending.get(conversation_id)
        if stored_request is None:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown or completed conversation_id '{conversation_id}'.",
            )
        try:
            data_request = await analyst_agent.resolve_clarification(
                original_question=stored_request["original_question"],
                pending_question=stored_request["clarification_question"],
                clarification=question,
            )
        except (LangChainException, OpenAIError, ValueError) as error:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent could not process the clarification.",
            ) from error
        original_question = stored_request["original_question"]
        clarifications = [
            {
                "question": stored_request["clarification_question"],
                "answer": question,
            }
        ]
        chart_type = stored_request["chart_type"]
    else:
        conversation_id = uuid.uuid4().hex
        original_question = question
        try:
            plan = await analyst_agent.interpret_question(question)
        except (LangChainException, OpenAIError, ValueError) as error:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent could not interpret the question.",
            ) from error

        if plan.needs_clarification:
            clarification_question = plan.clarification_question.strip()
            if not clarification_question:
                raise HTTPException(
                    status_code=502,
                    detail="The Analyst Agent returned an empty clarification.",
                )
            pending[conversation_id] = {
                "original_question": original_question,
                "clarification_question": clarification_question,
                "chart_type": analyst_agent.requested_chart_type(original_question),
            }
            return ClarificationResponse(
                status="needs_clarification",
                conversation_id=conversation_id,
                question=clarification_question,
            )

        data_request = plan.data_request.strip()
        if not data_request:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent returned an empty data request.",
            )
        clarifications = []
        chart_type = analyst_agent.requested_chart_type(original_question)

    try:
        results = await database_agent(data_request)
    except (
        DatabaseAgentError,
        LangChainException,
        OpenAIError,
        OSError,
        RuntimeError,
    ) as error:
        detail = (
            str(error)
            if isinstance(error, DatabaseAgentError)
            else "The Database Agent could not complete the query."
        )
        raise HTTPException(status_code=502, detail=detail) from error

    try:
        report = await analyst_agent.write_report(
            original_question=original_question,
            clarifications=clarifications,
            columns=results["columns"],
            rows=results["rows"],
        )
    except (LangChainException, OpenAIError, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail="The Analyst Agent could not write the report.",
        ) from error

    chart_url = None
    if chart_type != "none":
        chart_path = REPORTS_DIR / f"chart_{conversation_id}.png"
        chart_created = analyst_agent.render_chart(
            columns=results["columns"],
            rows=results["rows"],
            chart_type=chart_type,
            output_path=chart_path,
            title=original_question,
        )
        if chart_created:
            chart_url = str(
                request.url_for("get_chart", chart_name=chart_path.name)
            )
        elif results["rows"]:
            report += (
                "\nA chart could not be generated because the results did not "
                "contain a usable category and numeric value."
            )

    if body.conversation_id:
        pending.pop(body.conversation_id, None)

    return AnswerResponse(
        status="answered",
        conversation_id=conversation_id,
        report=report,
        results=results,
        chart_url=chart_url,
    )


@app.get("/charts/{chart_name}", name="get_chart")
def get_chart(chart_name: str):
    if not CHART_PATTERN.fullmatch(chart_name):
        raise HTTPException(status_code=404, detail="Chart not found.")
    chart_path = REPORTS_DIR / chart_name
    if not chart_path.is_file():
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(chart_path, media_type="image/png")
