import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from langchain_core.runnables import RunnableLambda

from analytics_ai.agents import analyst_agent
from analytics_ai.agents.analyst_agent import (
    ChartSpec,
    ChartSpecList,
    render_report_html,
    validate_chart_spec,
)
from app.api.router import get_chart
from app.utils import report_files


class ChartSpecificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_chart_spec_uses_columns_from_the_actual_result(self) -> None:
        chart_spec = ChartSpec(
            chart_type="bar",
            x_column="category",
            y_column="revenue",
            title="Revenue by category",
        )
        mock_model = MagicMock()
        mock_model.with_structured_output.return_value = RunnableLambda(
            lambda _: ChartSpecList(charts=[chart_spec])
        )
        with patch.object(analyst_agent, "model", mock_model):
            result = await analyst_agent.create_chart_specs(
                question="Show revenue by category as a bar chart",
                requested_type="bar",
                analysis_plan={"metric": "revenue"},
                columns=["category", "revenue"],
                rows=[{"category": "Coats", "revenue": 125.0}],
                max_charts=1,
            )

        self.assertEqual(result, [chart_spec])

    async def test_detailed_planner_returns_multiple_distinct_charts(self) -> None:
        charts = ChartSpecList(
            charts=[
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
                    title="Revenue trend",
                ),
            ]
        )
        mock_model = MagicMock()
        mock_model.with_structured_output.return_value = RunnableLambda(
            lambda _: charts
        )
        with patch.object(analyst_agent, "model", mock_model):
            result = await analyst_agent.create_chart_specs(
                question="Prepare a detailed report",
                requested_type="auto",
                analysis_plan={"metric": "revenue"},
                columns=["category", "revenue"],
                rows=[{"category": "Coats", "revenue": 125.0}],
                max_charts=4,
            )

        self.assertEqual(result, charts.charts)


class ChartOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.columns = ["category", "revenue"]
        self.rows = [
            {"category": "Coats", "revenue": 125.0},
            {"category": "Dresses", "revenue": 95.0},
        ]
        self.chart_spec = ChartSpec(
            chart_type="bar",
            x_column="category",
            y_column="revenue",
            title="Revenue by category",
            x_label="Product category",
            y_label="Revenue",
        )

    def test_rejects_chart_columns_not_in_query_results(self) -> None:
        invalid_spec = self.chart_spec.model_copy(update={"x_column": "brand"})

        with self.assertRaisesRegex(ValueError, "columns in the result"):
            validate_chart_spec(invalid_spec, self.columns, self.rows)

    def test_rejects_boolean_values_as_numeric_chart_data(self) -> None:
        rows = [{"category": "Coats", "revenue": True}]

        with self.assertRaisesRegex(ValueError, "numeric values"):
            validate_chart_spec(self.chart_spec, self.columns, rows)

    def test_rejects_negative_values_for_a_pie_chart(self) -> None:
        pie_spec = self.chart_spec.model_copy(
            update={"chart_type": "pie"}
        )
        rows = [
            {"category": "Coats", "revenue": 20.0},
            {"category": "Returns", "revenue": -5.0},
        ]

        with self.assertRaisesRegex(ValueError, "non-negative values"):
            validate_chart_spec(pie_spec, self.columns, rows)

    def test_renders_report_text_and_multiple_charts_in_self_contained_html(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / "chart.html"
            created = render_report_html(
                title="Revenue report",
                report_text="Top category: <script>alert(1)</script>Coats.",
                columns=self.columns,
                rows=self.rows,
                chart_specs=[
                    self.chart_spec,
                    self.chart_spec.model_copy(
                        update={
                            "chart_type": "line",
                            "title": "Revenue line",
                        }
                    ),
                ],
                output_path=output_path,
            )

            html = output_path.read_text(encoding="utf-8")

        self.assertTrue(created)
        self.assertEqual(html.count("Plotly.newPlot"), 2)
        self.assertIn("Revenue by category", html)
        self.assertIn("Revenue report", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertNotRegex(html, r"<(?:script|link)[^>]*(?:src|href)=")

    def test_renders_line_and_pie_charts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for chart_type in ("line", "pie"):
                with self.subTest(chart_type=chart_type):
                    output_path = Path(directory) / f"{chart_type}.html"
                    chart_spec = self.chart_spec.model_copy(
                        update={"chart_type": chart_type}
                    )

                    created = render_report_html(
                        title="Chart report",
                        report_text="Results shown below.",
                        columns=self.columns,
                        rows=self.rows,
                        chart_specs=[chart_spec],
                        output_path=output_path,
                    )

                    self.assertTrue(created)
                    self.assertIn(
                        "Plotly.newPlot",
                        output_path.read_text(encoding="utf-8"),
                    )

    def test_rejects_more_than_four_charts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, "at most four"):
                render_report_html(
                    title="Too many charts",
                    report_text="",
                    columns=self.columns,
                    rows=self.rows,
                    chart_specs=[self.chart_spec] * 5,
                    output_path=Path(directory) / "too-many.html",
                )


class ReportFormatTests(unittest.TestCase):
    def test_detects_explicit_report_formats(self) -> None:
        self.assertEqual(
            analyst_agent.requested_report_format(
                "Write a concise report with a chart."
            ),
            "concise_single_chart",
        )
        self.assertEqual(
            analyst_agent.requested_report_format(
                "Prepare a detailed report with multiple charts."
            ),
            "detailed_multiple_charts",
        )
        self.assertEqual(
            analyst_agent.requested_report_format(
                "Give me a text-only report."
            ),
            "text_only",
        )

    def test_unspecified_report_format_requires_a_choice(self) -> None:
        self.assertIsNone(
            analyst_agent.requested_report_format("Prepare a report of revenue.")
        )
        self.assertEqual(
            analyst_agent.parse_report_format("2"),
            "detailed_multiple_charts",
        )
        self.assertEqual(
            analyst_agent.parse_report_format("text only"),
            "text_only",
        )

    def test_chart_route_sandboxes_the_html_report(self) -> None:
        chart_name = "chart_0123456789abcdef0123456789abcdef.html"
        with tempfile.TemporaryDirectory() as directory:
            chart_path = Path(directory) / chart_name
            chart_path.write_text("<html></html>", encoding="utf-8")
            with patch.object(report_files, "REPORTS_DIR", Path(directory)):
                response = get_chart(chart_name)

        self.assertEqual(response.media_type, "text/html")
        self.assertIn("sandbox allow-scripts", response.headers["content-security-policy"])
        self.assertNotIn(
            "allow-same-origin",
            response.headers["content-security-policy"],
        )
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
