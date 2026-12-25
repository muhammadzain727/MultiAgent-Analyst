from dataclasses import dataclass
import uuid
from typing import Any, Literal

from fastapi import HTTPException, Request
from langchain_core.exceptions import LangChainException
from openai import OpenAIError
from redis.exceptions import RedisError
from starlette.concurrency import run_in_threadpool

from app.api.schemas import AnswerResponse, AskRequest, ClarificationResponse
from analytics_ai.agents import analyst_agent
from analytics_ai.agents.database_agent import DatabaseAgentError, database_agent
from analytics_ai.memory.postgres_memory import MemoryStoreError, PostgresMemory
from analytics_ai.memory.redis_memory import RedisMemory
from domain.business_catalog import BUSINESS_CATALOG
from app.utils import report_files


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
    analysis_plan: dict[str, Any]
    clarifications: list[dict[str, str]]
    chart_intent: analyst_agent.ChartIntent
    report_format: analyst_agent.ReportFormat | None


async def _save_pending_clarification(
    short_term_memory: RedisMemory,
    context: ConversationContext,
    original_question: str,
    clarification_question: str,
    clarifications: list[dict[str, str]],
    chart_intent: analyst_agent.ChartIntent,
) -> ClarificationResponse:
    clarification_context = {
        "user_id": context.user_id,
        "original_question": original_question,
        "pending_clarification": clarification_question,
        "pending_report_format": None,
        "clarifications": clarifications,
        "chart_intent": chart_intent,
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


REPORT_FORMAT_QUESTION = (
    "What report format would you prefer?\n"
    "1. Concise written summary with one chart\n"
    "2. Detailed written report with multiple relevant charts\n"
    "3. Text-only report, no charts\n"
    "Reply with 1, 2, or 3."
)


async def _save_pending_report_format(
    short_term_memory: RedisMemory,
    context: ConversationContext,
    original_question: str,
    analysis_plan: dict[str, Any],
    clarifications: list[dict[str, str]],
    chart_intent: analyst_agent.ChartIntent,
) -> ClarificationResponse:
    pending_report_format = {
        "original_question": original_question,
        "analysis_plan": analysis_plan,
        "clarifications": clarifications,
        "chart_intent": chart_intent,
    }
    session = {
        "user_id": context.user_id,
        "pending_clarification": None,
        "pending_report_format": pending_report_format,
    }
    try:
        await short_term_memory.add_message(
            context.conversation_id,
            "assistant",
            REPORT_FORMAT_QUESTION,
            context.user_id,
        )
        await short_term_memory.save_session_context(
            context.conversation_id,
            session,
            context.user_id,
        )
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Could not save the pending report format to Redis memory.",
        ) from None
    return ClarificationResponse(
        status="needs_clarification",
        conversation_id=context.conversation_id,
        question=REPORT_FORMAT_QUESTION,
    )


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
                "pending_report_format": None,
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
    pending_report_format = context.session.get("pending_report_format")
    if pending_report_format:
        if not isinstance(pending_report_format, dict):
            raise HTTPException(
                status_code=500,
                detail="The pending report format is invalid.",
            )
        original_question = pending_report_format.get("original_question")
        analysis_plan = pending_report_format.get("analysis_plan")
        clarifications = pending_report_format.get("clarifications")
        chart_intent = pending_report_format.get("chart_intent")
        if (
            not isinstance(original_question, str)
            or not isinstance(analysis_plan, dict)
            or not isinstance(clarifications, list)
            or chart_intent
            not in {"none", "auto", "bar", "line", "pie"}
        ):
            raise HTTPException(
                status_code=500,
                detail="The pending report format is incomplete.",
            )
        report_format = analyst_agent.parse_report_format(body.question)
        if report_format is None:
            return await _save_pending_report_format(
                short_term_memory,
                context,
                original_question,
                analysis_plan,
                clarifications,
                chart_intent,
            )
        return PreparedRequest(
            original_question=original_question,
            analysis_plan=analysis_plan,
            clarifications=clarifications,
            chart_intent=chart_intent,
            report_format=report_format,
        )

    pending_question = context.session.get("pending_clarification")
    if pending_question:
        try:
            plan = await analyst_agent.resolve_clarification(
                original_question=context.session["original_question"],
                pending_question=pending_question,
                clarification=body.question,
                memory_context=context.memories,
                recent_messages=context.recent_messages,
                business_context=BUSINESS_CATALOG,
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
        chart_intent = context.session.get(
            "chart_intent", analyst_agent.requested_chart_type(original_question)
        )
    else:
        original_question = body.question
        try:
            plan = await analyst_agent.interpret_question(
                body.question,
                memory_context=context.memories,
                recent_messages=context.recent_messages,
                business_context=BUSINESS_CATALOG,
            )
        except (LangChainException, OpenAIError, ValueError) as error:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent could not interpret the question.",
            ) from error

        clarifications = []
        chart_intent = analyst_agent.requested_chart_type(original_question)

    if plan.needs_clarification:
        clarification_question = plan.clarification_question.strip()
        if not clarification_question:
            raise HTTPException(
                status_code=502,
                detail="The Analyst Agent returned an empty clarification.",
            )
        return await _save_pending_clarification(
            short_term_memory,
            context,
            original_question,
            clarification_question,
            clarifications,
            chart_intent,
        )

    report_format = None
    if analyst_agent.is_report_request(original_question):
        report_format = analyst_agent.requested_report_format(original_question)
        if report_format is None:
            return await _save_pending_report_format(
                short_term_memory,
                context,
                original_question,
                plan.model_dump(mode="json"),
                clarifications,
                chart_intent,
            )

    return PreparedRequest(
        original_question=original_question,
        analysis_plan=plan.model_dump(mode="json"),
        clarifications=clarifications,
        chart_intent=chart_intent,
        report_format=report_format,
    )


async def _run_database_query(analysis_plan: dict[str, Any]) -> dict[str, Any]:
    try:
        return await database_agent(analysis_plan)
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
            report_format=prepared.report_format,
        )
    except (LangChainException, OpenAIError, ValueError) as error:
        raise HTTPException(
            status_code=502,
            detail="The Analyst Agent could not write the report.",
        ) from error


async def _render_requested_report(
    request: Request,
    context: ConversationContext,
    prepared: PreparedRequest,
    results: dict[str, Any],
    report_text: str,
) -> tuple[str, str | None]:
    if prepared.report_format == "text_only":
        return "", None
    if prepared.report_format == "detailed_multiple_charts":
        max_charts = 4
    elif prepared.report_format == "concise_single_chart":
        max_charts = 1
    else:
        max_charts = 1 if prepared.chart_intent != "none" else 0
    if max_charts == 0:
        return "", None

    chart_intent = prepared.chart_intent
    if chart_intent == "none":
        chart_intent = "auto"

    try:
        chart_specs = await analyst_agent.create_chart_specs(
            question=prepared.original_question,
            requested_type=chart_intent,
            analysis_plan=prepared.analysis_plan,
            columns=results["columns"],
            rows=results["rows"],
            max_charts=max_charts,
        )
    except (LangChainException, OpenAIError, ValueError):
        return (
            "\nCharts could not be generated because their specifications were "
            "unavailable or invalid.",
            None,
        )
    if not chart_specs:
        return (
            "\nCharts could not be generated because the results do not support "
            "a suitable visualization.",
            None,
        )

    report_path = report_files.report_path(context.conversation_id)
    report_created = await run_in_threadpool(
        analyst_agent.render_report_html,
        title=prepared.original_question,
        report_text=report_text,
        columns=results["columns"],
        rows=results["rows"],
        chart_specs=chart_specs,
        output_path=report_path,
    )
    if not report_created:
        return "\nA report chart could not be generated from these results.", None
    chart_url = str(request.url_for("get_chart", chart_name=report_path.name))
    return "", chart_url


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
                "pending_report_format": None,
                "clarifications": [],
            },
            context.user_id,
        )
    except RedisError:
        raise HTTPException(
            status_code=503,
            detail="Could not update short-term conversation memory in Redis.",
        ) from None


async def process_ask(
    request: Request,
    body: AskRequest,
) -> ClarificationResponse | AnswerResponse:
    context = await _load_conversation_context(request, body)
    short_term_memory: RedisMemory = request.app.state.short_term_memory
    long_term_memory: PostgresMemory = request.app.state.long_term_memory
    prepared = await _prepare_request(body, context, short_term_memory)
    if isinstance(prepared, ClarificationResponse):
        return prepared

    results = await _run_database_query(prepared.analysis_plan)
    report = await _write_answer_report(prepared, results, context.memories)
    chart_note, chart_url = await _render_requested_report(
        request, context, prepared, results, report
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


