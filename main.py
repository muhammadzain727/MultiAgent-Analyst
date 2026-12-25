from contextlib import asynccontextmanager
from dataclasses import dataclass
import re
import uuid
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from langchain_core.exceptions import LangChainException
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from agents import analyst_agent
from agents.database_agent import DatabaseAgentError, database_agent
from memory.postgres_memory import MemoryStoreError, PostgresMemory
from memory.redis_memory import RedisMemory

load_dotenv()

REPORTS_DIR = Path(__file__).resolve().parent / "reports"
CHART_PATTERN = re.compile(r"chart_[a-f0-9]{32}\.png\Z")


@asynccontextmanager
async def lifespan(application: FastAPI):
    short_term_memory: RedisMemory | None = None
    long_term_memory: PostgresMemory | None = None
    try:
        short_term_memory = RedisMemory()
        await short_term_memory.ping()
    except (OSError, RedisError, ValueError):
        if short_term_memory is not None:
            await short_term_memory.close()
        raise RuntimeError(
            "Could not connect to Redis short-term memory. Check REDIS_URL and "
            "the Redis service."
        ) from None

    try:
        long_term_memory = PostgresMemory()
        await run_in_threadpool(long_term_memory.initialize)
    except MemoryStoreError as error:
        await short_term_memory.close()
        if long_term_memory is not None:
            long_term_memory.close()
        raise RuntimeError(str(error)) from None

    assert short_term_memory is not None
    assert long_term_memory is not None
    application.state.short_term_memory = short_term_memory
    application.state.long_term_memory = long_term_memory
    try:
        yield
    finally:
        await short_term_memory.close()
        long_term_memory.close()


app = FastAPI(title="MultiAgent Analyst", version="0.2.0", lifespan=lifespan)


class AskRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    question: str = Field(min_length=1)
    conversation_id: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{32}$",
    )
    user_id: str | None = Field(default=None, min_length=1, max_length=128)


class ClarificationResponse(BaseModel):
    status: Literal["needs_clarification"]
    conversation_id: str
    question: str


class AnswerResponse(BaseModel):
    status: Literal["answered"]
    conversation_id: str
    report: str
    results: dict[str, Any]
    chart_url: str | None = None
    long_term_memory_status: Literal[
        "saved", "no_new_memories", "disabled", "unavailable"
    ]


@dataclass
class ConversationContext:
    conversation_id: str
    user_id: str | None
    session: dict[str, Any]
    recent_messages: list[dict[str, Any]]
    memories: list[dict[str, Any]]


@dataclass
class PreparedRequest:
    original_question: str
    data_request: str
    clarifications: list[dict[str, str]]
    chart_type: analyst_agent.ChartType


async def _load_conversation_context(
    request: Request, body: AskRequest
) -> ConversationContext:
    short_term_memory: RedisMemory = request.app.state.short_term_memory
    long_term_memory: PostgresMemory = request.app.state.long_term_memory
    conversation_id = body.conversation_id

    try:
        if conversation_id is None:
            conversation_id = uuid.uuid4().hex
            user_id = body.user_id
            session = {
                "user_id": user_id,
                "pending_clarification": None,
            }
            await short_term_memory.add_message(
                conversation_id, "user", body.question, user_id
            )
            await short_term_memory.save_session_context(
                conversation_id, session, user_id
            )
        else:
            session = await short_term_memory.get_session_context(conversation_id)
            if (
                session is None
                or (
                    body.user_id
                    and session.get("user_id")
                    and body.user_id != session["user_id"]
                )
            ):
                raise HTTPException(
                    status_code=404,
                    detail="Unknown or expired conversation_id.",
                )
            user_id = body.user_id or session.get("user_id")
            await short_term_memory.add_message(
                conversation_id, "user", body.question, user_id
            )
        recent_messages = await short_term_memory.get_messages(conversation_id)
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Short-term memory is unavailable. Check the Redis service.",
        ) from None

    try:
        memories = (
            await run_in_threadpool(long_term_memory.get_memories, user_id)
            if user_id
            else []
        )
    except MemoryStoreError:
        raise HTTPException(
            status_code=503,
            detail="Long-term memory is unavailable. Check the agent-memory PostgreSQL database.",
        ) from None

    return ConversationContext(
        conversation_id=conversation_id,
        user_id=user_id,
        session=session,
        recent_messages=recent_messages,
        memories=memories,
    )


async def _prepare_request(
    body: AskRequest,
    context: ConversationContext,
    short_term_memory: RedisMemory,
) -> PreparedRequest | ClarificationResponse:
    pending_question = context.session.get("pending_clarification")
    if pending_question:
        try:
            data_request = await analyst_agent.resolve_clarification(
                original_question=context.session["original_question"],
                pending_question=pending_question,
                clarification=body.question,
                memory_context=context.memories,
                recent_messages=context.recent_messages,
            )
        except (LangChainException, OpenAIError, ValueError) as error:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent could not process the clarification.",
            ) from error

        original_question = context.session["original_question"]
        clarifications = context.session.get("clarifications", []) + [
            {"question": pending_question, "answer": body.question}
        ]
        chart_type = context.session.get(
            "chart_type", analyst_agent.requested_chart_type(original_question)
        )
    else:
        original_question = body.question
        try:
            plan = await analyst_agent.interpret_question(
                body.question,
                memory_context=context.memories,
                recent_messages=context.recent_messages,
            )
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
            chart_type = analyst_agent.requested_chart_type(original_question)
            clarification_context = {
                "user_id": context.user_id,
                "original_question": original_question,
                "pending_clarification": clarification_question,
                "clarifications": [],
                "chart_type": chart_type,
            }
            try:
                await short_term_memory.add_message(
                    context.conversation_id,
                    "assistant",
                    clarification_question,
                    context.user_id,
                )
                await short_term_memory.save_session_context(
                    context.conversation_id,
                    clarification_context,
                    context.user_id,
                )
            except RedisError:
                raise HTTPException(
                    status_code=503,
                    detail="Could not save the pending question to Redis memory.",
                ) from None
            return ClarificationResponse(
                status="needs_clarification",
                conversation_id=context.conversation_id,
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

    return PreparedRequest(
        original_question=original_question,
        data_request=data_request,
        clarifications=clarifications,
        chart_type=chart_type,
    )


async def _run_database_query(data_request: str) -> dict[str, Any]:
    try:
        return await database_agent(data_request)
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


async def _write_answer_report(
    prepared: PreparedRequest,
    results: dict[str, Any],
    memories: list[dict[str, Any]],
) -> str:
    try:
        return await analyst_agent.write_report(
            original_question=prepared.original_question,
            clarifications=prepared.clarifications,
            columns=results["columns"],
            rows=results["rows"],
            memory_context=memories,
        )
    except (LangChainException, OpenAIError, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail="The Analyst Agent could not write the report.",
        ) from error


def _render_requested_chart(
    request: Request,
    context: ConversationContext,
    prepared: PreparedRequest,
    results: dict[str, Any],
) -> tuple[str, str | None]:
    chart_note = ""
    chart_url = None
    if prepared.chart_type == "none":
        return chart_note, chart_url

    chart_path = REPORTS_DIR / f"chart_{context.conversation_id}.png"
    chart_created = analyst_agent.render_chart(
        columns=results["columns"],
        rows=results["rows"],
        chart_type=prepared.chart_type,
        output_path=chart_path,
        title=prepared.original_question,
    )
    if chart_created:
        chart_url = str(request.url_for("get_chart", chart_name=chart_path.name))
    elif results["rows"]:
        chart_note = (
            "\nA chart could not be generated because the results did not "
            "contain a usable category and numeric value."
        )
    return chart_note, chart_url


async def _save_long_term_memories(
    context: ConversationContext,
    prepared: PreparedRequest,
    report: str,
    long_term_memory: PostgresMemory,
) -> Literal["saved", "no_new_memories", "disabled", "unavailable"]:
    if not context.user_id:
        return "disabled"

    try:
        candidates = await analyst_agent.extract_long_term_memories(
            original_question=prepared.original_question,
            clarifications=prepared.clarifications,
            report=report,
        )
        saved_count = await run_in_threadpool(
            long_term_memory.save_memories,
            context.user_id,
            context.conversation_id,
            candidates,
        )
    except (LangChainException, OpenAIError, MemoryStoreError, ValueError):
        return "unavailable"
    return "saved" if saved_count else "no_new_memories"


async def _save_completed_conversation(
    short_term_memory: RedisMemory,
    context: ConversationContext,
    report: str,
) -> None:
    try:
        await short_term_memory.add_message(
            context.conversation_id, "assistant", report, context.user_id
        )
        await short_term_memory.save_session_context(
            context.conversation_id,
            {
                "user_id": context.user_id,
                "pending_clarification": None,
                "clarifications": [],
            },
            context.user_id,
        )
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Could not update short-term conversation memory in Redis.",
        ) from None


@app.post(
    "/ask",
    response_model=ClarificationResponse | AnswerResponse,
    response_model_exclude_none=True,
)
async def ask(request: Request, body: AskRequest):
    context = await _load_conversation_context(request, body)
    short_term_memory: RedisMemory = request.app.state.short_term_memory
    long_term_memory: PostgresMemory = request.app.state.long_term_memory
    prepared = await _prepare_request(body, context, short_term_memory)
    if isinstance(prepared, ClarificationResponse):
        return prepared

    results = await _run_database_query(prepared.data_request)
    report = await _write_answer_report(prepared, results, context.memories)
    chart_note, chart_url = _render_requested_chart(
        request, context, prepared, results
    )
    report += chart_note
    memory_status = await _save_long_term_memories(
        context, prepared, report, long_term_memory
    )
    await _save_completed_conversation(short_term_memory, context, report)

    return AnswerResponse(
        status="answered",
        conversation_id=context.conversation_id,
        report=report,
        results=results,
        chart_url=chart_url,
        long_term_memory_status=memory_status,
    )


@app.get("/charts/{chart_name}", name="get_chart")
def get_chart(chart_name: str):
    if not CHART_PATTERN.fullmatch(chart_name):
        raise HTTPException(status_code=404, detail="Chart not found.")
    chart_path = REPORTS_DIR / chart_name
    if not chart_path.is_file():
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(chart_path, media_type="image/png")
