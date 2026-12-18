from contextlib import asynccontextmanager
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


@app.post(
    "/ask",
    response_model=ClarificationResponse | AnswerResponse,
    response_model_exclude_none=True,
)
async def ask(request: Request, body: AskRequest):
    question = body.question
    conversation_id = body.conversation_id
    is_new_session = conversation_id is None
    short_term_memory: RedisMemory = request.app.state.short_term_memory
    long_term_memory: PostgresMemory = request.app.state.long_term_memory
    try:
        if not is_new_session:
            assert conversation_id is not None
            session_context = await short_term_memory.get_session_context(
                conversation_id
            )
            if (
                session_context is None
                or (
                    body.user_id
                    and session_context.get("user_id")
                    and body.user_id != session_context["user_id"]
                )
            ):
                raise HTTPException(
                    status_code=404,
                    detail="Unknown or expired conversation_id.",
                )
            user_id = body.user_id or session_context.get("user_id")
            await short_term_memory.add_message(
                conversation_id, "user", question, user_id
            )
        else:
            conversation_id = uuid.uuid4().hex
            user_id = body.user_id
            session_context = {
                "user_id": user_id,
                "pending_clarification": None,
            }
            await short_term_memory.add_message(
                conversation_id, "user", question, user_id
            )
            await short_term_memory.save_session_context(
                conversation_id, session_context, user_id
            )
        recent_messages = await short_term_memory.get_messages(conversation_id)
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Short-term memory is unavailable. Check the Redis service.",
        ) from None

    try:
        memory_context = (
            await run_in_threadpool(long_term_memory.get_memories, user_id)
            if user_id
            else []
        )
    except MemoryStoreError:
        raise HTTPException(
            status_code=503,
            detail="Long-term memory is unavailable. Check the agent-memory PostgreSQL database.",
        ) from None

    if is_new_session:
        pending_question = None
    else:
        pending_question = session_context.get("pending_clarification")

    if pending_question:
        try:
            data_request = await analyst_agent.resolve_clarification(
                original_question=session_context["original_question"],
                pending_question=pending_question,
                clarification=question,
                memory_context=memory_context,
                recent_messages=recent_messages,
            )
        except (LangChainException, OpenAIError, ValueError) as error:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent could not process the clarification.",
            ) from error
        original_question = session_context["original_question"]
        clarifications = session_context.get("clarifications", []) + [
            {"question": pending_question, "answer": question}
        ]
        chart_type = session_context.get(
            "chart_type", analyst_agent.requested_chart_type(original_question)
        )
    else:
        original_question = question
        try:
            plan = await analyst_agent.interpret_question(
                question,
                memory_context=memory_context,
                recent_messages=recent_messages,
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
                "user_id": user_id,
                "original_question": original_question,
                "pending_clarification": clarification_question,
                "clarifications": [],
                "chart_type": chart_type,
            }
            try:
                await short_term_memory.add_message(
                    conversation_id,
                    "assistant",
                    clarification_question,
                    user_id,
                )
                await short_term_memory.save_session_context(
                    conversation_id, clarification_context, user_id
                )
            except RedisError:
                raise HTTPException(
                    status_code=503,
                    detail="Could not save the pending question to Redis memory.",
                ) from None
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
            memory_context=memory_context,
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

    memory_status: Literal[
        "saved", "no_new_memories", "disabled", "unavailable"
    ] = "disabled" if not user_id else "unavailable"
    if user_id:
        try:
            candidates = await analyst_agent.extract_long_term_memories(
                original_question=original_question,
                clarifications=clarifications,
                report=report,
            )
            saved_count = await run_in_threadpool(
                long_term_memory.save_memories,
                user_id,
                conversation_id,
                candidates,
            )
            memory_status = "saved" if saved_count else "no_new_memories"
        except (LangChainException, OpenAIError, MemoryStoreError, ValueError):
            memory_status = "unavailable"

    try:
        await short_term_memory.add_message(
            conversation_id, "assistant", report, user_id
        )
        await short_term_memory.save_session_context(
            conversation_id,
            {
                "user_id": user_id,
                "pending_clarification": None,
                "clarifications": [],
            },
            user_id,
        )
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Could not update short-term conversation memory in Redis.",
        ) from None

    return AnswerResponse(
        status="answered",
        conversation_id=conversation_id,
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
