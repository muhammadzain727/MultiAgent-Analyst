import unittest
from unittest.mock import AsyncMock, patch

from analytics_ai.agents import database_agent


class DatabaseAgentVerificationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.analysis_plan = {
            "metric": "revenue",
            "metric_definition": "Sum order_items.line_revenue as stored.",
            "dimensions": ["product"],
            "filters": [],
            "date_range": None,
            "time_grain": None,
            "assumptions": [],
            "unresolved_ambiguities": [],
            "needs_clarification": False,
            "clarification_question": "",
            "data_request": "Rank products by revenue.",
        }
        self.schema = {
            "dialect": "postgresql",
            "tables": [],
            "business_catalog": {"metrics": {"revenue": "line revenue"}},
        }
        self.result = {"columns": ["product", "revenue"], "rows": []}

    async def test_repairs_a_result_once_then_accepts_verified_result(self) -> None:
        with (
            patch.object(
                database_agent,
                "call_tool",
                new=AsyncMock(side_effect=[self.schema, self.result, self.result]),
            ),
            patch.object(
                database_agent,
                "_generate_sql",
                new=AsyncMock(side_effect=["SELECT wrong", "SELECT right"]),
            ) as generate_sql,
            patch.object(
                database_agent,
                "_verify_result",
                new=AsyncMock(
                    side_effect=[
                        database_agent.ResultVerification(
                            answers_plan=False,
                            issues=["The revenue metric is missing."],
                        ),
                        database_agent.ResultVerification(answers_plan=True),
                    ]
                ),
            ),
        ):
            result = await database_agent.database_agent(self.analysis_plan)

        self.assertEqual(result, self.result)
        self.assertEqual(generate_sql.await_count, 2)
        self.assertIn(
            "The revenue metric is missing.",
            generate_sql.await_args_list[1].kwargs["safe_error"],
        )

    async def test_stops_when_the_single_result_repair_still_fails(self) -> None:
        with (
            patch.object(
                database_agent,
                "call_tool",
                new=AsyncMock(side_effect=[self.schema, self.result, self.result]),
            ),
            patch.object(
                database_agent,
                "_generate_sql",
                new=AsyncMock(side_effect=["SELECT wrong", "SELECT still_wrong"]),
            ) as generate_sql,
            patch.object(
                database_agent,
                "_verify_result",
                new=AsyncMock(
                    return_value=database_agent.ResultVerification(
                        answers_plan=False,
                        issues=["The requested dimension is missing."],
                    )
                ),
            ),
        ):
            with self.assertRaisesRegex(
                database_agent.DatabaseAgentError,
                "did not answer the analysis plan",
            ):
                await database_agent.database_agent(self.analysis_plan)

        self.assertEqual(generate_sql.await_count, 2)

    async def test_rejects_an_unstructured_database_request(self) -> None:
        with patch.object(database_agent, "call_tool", new=AsyncMock()) as call_tool:
            with self.assertRaisesRegex(
                database_agent.DatabaseAgentError,
                "invalid analysis plan",
            ):
                await database_agent.database_agent({"data_request": None})

        call_tool.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
