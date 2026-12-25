import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from analytics_ai.agents.analyst_agent import AnalysisPlan, ChartSpec
from app.api.router import ask
from app.api.schemas import AnswerResponse, AskRequest, ClarificationResponse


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
            metric="order count",
            metric_definition="Count distinct orders.order_id.",
            data_request="Count orders.",
            needs_clarification=False,
            clarification_question="",
        )
        query_results = {
            "columns": ["order_count"],
            "rows": [{"order_count": 4}],
        }

        with (
            patch(
                "app.services.analytics_workflow.analyst_agent.interpret_question",
                new=AsyncMock(return_value=plan),
            ),
            patch(
                "app.services.analytics_workflow.database_agent",
                new=AsyncMock(return_value=query_results),
            ) as database_agent,
            patch(
                "app.services.analytics_workflow.analyst_agent.write_report",
                new=AsyncMock(return_value="There were four orders."),
            ),
            patch(
                "app.services.analytics_workflow.analyst_agent.render_report_html",
            ) as render_report_html,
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
        database_agent.assert_awaited_once_with(plan.model_dump(mode="json"))
        render_report_html.assert_not_called()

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
            unresolved_ambiguities=["The meaning of 'sold the most' is unclear."],
        )
        resolved_plan = AnalysisPlan(
            metric="revenue",
            metric_definition="Sum order_items.line_revenue as stored.",
            dimensions=["product"],
            date_range="last month",
            data_request="Rank products by revenue last month.",
            needs_clarification=False,
            clarification_question="",
        )

        with (
            patch(
                "app.services.analytics_workflow.analyst_agent.interpret_question",
                new=AsyncMock(return_value=clarification_plan),
            ) as interpret_question,
            patch(
                "app.services.analytics_workflow.analyst_agent.resolve_clarification",
                new=AsyncMock(return_value=resolved_plan),
            ) as resolve_clarification,
            patch(
                "app.services.analytics_workflow.database_agent",
                new=AsyncMock(
                    return_value={
                        "columns": ["product", "revenue"],
                        "rows": [{"product": "Coat", "revenue": 120.0}],
                    }
                ),
            ) as database_agent,
            patch(
                "app.services.analytics_workflow.analyst_agent.write_report",
                new=AsyncMock(return_value="Coat had the highest revenue."),
            ),
            patch(
                "app.services.analytics_workflow.analyst_agent.create_chart_specs",
                new=AsyncMock(
                    return_value=[
                        ChartSpec(
                            chart_type="bar",
                            x_column="product",
                            y_column="revenue",
                            title="Revenue by product",
                        )
                    ]
                ),
            ) as create_chart_specs,
            patch(
                "app.services.analytics_workflow.analyst_agent.render_report_html",
                return_value=True,
            ),
        ):
            clarification = await ask(
                request,
                AskRequest(question=original_question),
            )
            self.assertIsInstance(clarification, ClarificationResponse)
            database_agent.assert_not_awaited()
            interpret_question.assert_awaited_once()
            self.assertIn(
                "metrics",
                interpret_question.await_args.kwargs["business_context"],
            )

            answer = await ask(
                request,
                AskRequest(
                    question="By revenue",
                    conversation_id=clarification.conversation_id,
                ),
            )

        self.assertIsInstance(answer, AnswerResponse)
        self.assertEqual(answer.report, "Coat had the highest revenue.")
        self.assertTrue(answer.chart_url.endswith(".html"))
        create_chart_specs.assert_awaited_once()
        self.assertEqual(
            create_chart_specs.await_args.kwargs["max_charts"],
            1,
        )
        resolve_clarification.assert_awaited_once()
        self.assertEqual(
            resolve_clarification.await_args.kwargs["original_question"],
            original_question,
        )
        self.assertEqual(
            resolve_clarification.await_args.kwargs["clarification"],
            "By revenue",
        )
        database_agent.assert_awaited_once_with(resolved_plan.model_dump(mode="json"))

    async def test_unspecified_report_format_is_clarified_before_database_query(
        self,
    ) -> None:
        redis_memory = FakeRedisMemory()
        request = FakeRequest(redis_memory)
        plan = AnalysisPlan(
            metric="revenue",
            metric_definition="Sum order_items.line_revenue.",
            dimensions=["category"],
            data_request="Return revenue by category.",
            needs_clarification=False,
            clarification_question="",
        )
        query_results = {
            "columns": ["category", "revenue"],
            "rows": [{"category": "Coats", "revenue": 125.0}],
        }
        charts = [
            ChartSpec(
                chart_type="bar",
                x_column="category",
                y_column="revenue",
                title="Revenue by category",
            ),
            ChartSpec(
                chart_type="line",
                x_column="category",
                y_column="revenue",
                title="Revenue by category over time",
            ),
        ]

        with (
            patch(
                "app.services.analytics_workflow.analyst_agent.interpret_question",
                new=AsyncMock(return_value=plan),
            ),
            patch(
                "app.services.analytics_workflow.database_agent",
                new=AsyncMock(return_value=query_results),
            ) as database_agent,
            patch(
                "app.services.analytics_workflow.analyst_agent.write_report",
                new=AsyncMock(return_value="Revenue was highest for coats."),
            ) as write_report,
            patch(
                "app.services.analytics_workflow.analyst_agent.create_chart_specs",
                new=AsyncMock(return_value=charts),
            ) as create_chart_specs,
            patch(
                "app.services.analytics_workflow.analyst_agent.render_report_html",
                return_value=True,
            ),
        ):
            clarification = await ask(
                request,
                AskRequest(question="Prepare a report of revenue by category."),
            )
            self.assertIsInstance(clarification, ClarificationResponse)
            database_agent.assert_not_awaited()
            self.assertIn("multiple relevant charts", clarification.question)

            response = await ask(
                request,
                AskRequest(
                    question="2",
                    conversation_id=clarification.conversation_id,
                ),
            )

        self.assertIsInstance(response, AnswerResponse)
        self.assertEqual(response.report, "Revenue was highest for coats.")
        self.assertTrue(response.chart_url.endswith(".html"))
        database_agent.assert_awaited_once_with(plan.model_dump(mode="json"))
        self.assertEqual(
            write_report.await_args.kwargs["report_format"],
            "detailed_multiple_charts",
        )
        self.assertEqual(create_chart_specs.await_args.kwargs["max_charts"], 4)

    async def test_text_only_report_does_not_plan_or_render_charts(self) -> None:
        redis_memory = FakeRedisMemory()
        request = FakeRequest(redis_memory)
        plan = AnalysisPlan(
            metric="revenue",
            metric_definition="Sum order_items.line_revenue.",
            data_request="Return total revenue.",
            needs_clarification=False,
            clarification_question="",
        )

        with (
            patch(
                "app.services.analytics_workflow.analyst_agent.interpret_question",
                new=AsyncMock(return_value=plan),
            ),
            patch(
                "app.services.analytics_workflow.database_agent",
                new=AsyncMock(
                    return_value={
                        "columns": ["revenue"],
                        "rows": [{"revenue": 125.0}],
                    }
                ),
            ),
            patch(
                "app.services.analytics_workflow.analyst_agent.write_report",
                new=AsyncMock(return_value="Revenue was 125."),
            ) as write_report,
            patch(
                "app.services.analytics_workflow.analyst_agent.create_chart_specs",
                new=AsyncMock(),
            ) as create_chart_specs,
            patch(
                "app.services.analytics_workflow.analyst_agent.render_report_html"
            ) as render_report_html,
        ):
            response = await ask(
                request,
                AskRequest(question="Give me a text-only report of revenue."),
            )

        self.assertIsInstance(response, AnswerResponse)
        self.assertIsNone(response.chart_url)
        self.assertEqual(
            write_report.await_args.kwargs["report_format"],
            "text_only",
        )
        create_chart_specs.assert_not_awaited()
        render_report_html.assert_not_called()


if __name__ == "__main__":
    unittest.main()
