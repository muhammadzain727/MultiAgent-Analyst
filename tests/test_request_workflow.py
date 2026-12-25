import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agents.analyst_agent import AnalysisPlan
from main import AnswerResponse, AskRequest, ClarificationResponse, ask


class FakeRedisMemory:
    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.messages: dict[str, list[dict[str, str]]] = {}

    async def add_message(
        self, conversation_id: str, role: str, content: str, user_id: str | None
    ) -> None:
        self.messages.setdefault(conversation_id, []).append(
            {"role": role, "content": content}
        )

    async def get_session_context(self, conversation_id: str) -> dict | None:
        return self.sessions.get(conversation_id)

    async def save_session_context(
        self,
        conversation_id: str,
        context: dict,
        user_id: str | None,
    ) -> None:
        self.sessions[conversation_id] = context

    async def get_messages(self, conversation_id: str) -> list[dict[str, str]]:
        return self.messages.get(conversation_id, [])


class FakeRequest:
    def __init__(self, redis_memory: FakeRedisMemory) -> None:
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                short_term_memory=redis_memory,
                long_term_memory=SimpleNamespace(
                    get_memories=lambda user_id: [],
                    save_memories=lambda user_id, conversation_id, memories: 0,
                ),
            )
        )

    def url_for(self, route_name: str, **path_params: str) -> str:
        return f"/{route_name}/{path_params['chart_name']}"


class AskWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_question_returns_report_without_chart(self) -> None:
        redis_memory = FakeRedisMemory()
        request = FakeRequest(redis_memory)
        plan = AnalysisPlan(
            needs_clarification=False,
            clarification_question="",
            data_request="Count orders.",
        )
        query_results = {
            "columns": ["order_count"],
            "rows": [{"order_count": 4}],
        }

        with (
            patch(
                "main.analyst_agent.interpret_question",
                new=AsyncMock(return_value=plan),
            ),
            patch(
                "main.database_agent",
                new=AsyncMock(return_value=query_results),
            ) as database_agent,
            patch(
                "main.analyst_agent.write_report",
                new=AsyncMock(return_value="There were four orders."),
            ),
            patch(
                "main.analyst_agent.render_chart",
            ) as render_chart,
        ):
            response = await ask(
                request,
                AskRequest(question="How many orders were placed?"),
            )

        self.assertIsInstance(response, AnswerResponse)
        self.assertEqual(response.report, "There were four orders.")
        self.assertEqual(response.results, query_results)
        self.assertIsNone(response.chart_url)
        self.assertEqual(response.long_term_memory_status, "disabled")
        database_agent.assert_awaited_once_with("Count orders.")
        render_chart.assert_not_called()

    async def test_clarification_resumes_original_question_and_chart_request(self) -> None:
        redis_memory = FakeRedisMemory()
        request = FakeRequest(redis_memory)
        original_question = (
            "Which products sold the most last month? Show me a bar chart."
        )
        clarification_plan = AnalysisPlan(
            needs_clarification=True,
            clarification_question="By units or by revenue?",
            data_request="",
        )

        with (
            patch(
                "main.analyst_agent.interpret_question",
                new=AsyncMock(return_value=clarification_plan),
            ),
            patch(
                "main.analyst_agent.resolve_clarification",
                new=AsyncMock(return_value="Rank products by revenue last month."),
            ) as resolve_clarification,
            patch(
                "main.database_agent",
                new=AsyncMock(
                    return_value={
                        "columns": ["product", "revenue"],
                        "rows": [{"product": "Coat", "revenue": 120.0}],
                    }
                ),
            ) as database_agent,
            patch(
                "main.analyst_agent.write_report",
                new=AsyncMock(return_value="Coat had the highest revenue."),
            ),
            patch("main.analyst_agent.render_chart", return_value=True),
        ):
            clarification = await ask(
                request,
                AskRequest(question=original_question),
            )
            self.assertIsInstance(clarification, ClarificationResponse)
            database_agent.assert_not_awaited()

            answer = await ask(
                request,
                AskRequest(
                    question="By revenue",
                    conversation_id=clarification.conversation_id,
                ),
            )

        self.assertIsInstance(answer, AnswerResponse)
        self.assertEqual(answer.report, "Coat had the highest revenue.")
        self.assertTrue(answer.chart_url.endswith(".png"))
        resolve_clarification.assert_awaited_once()
        self.assertEqual(
            resolve_clarification.await_args.kwargs["original_question"],
            original_question,
        )
        self.assertEqual(
            resolve_clarification.await_args.kwargs["clarification"],
            "By revenue",
        )
        database_agent.assert_awaited_once_with(
            "Rank products by revenue last month."
        )


if __name__ == "__main__":
    unittest.main()
