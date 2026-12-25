import re
from pathlib import Path

REPORTS_DIR = Path(__file__).resolve().parents[2] / "reports"
CHART_PATTERN = re.compile(r"chart_[a-f0-9]{32}\.html\Z")


def report_path(conversation_id: str) -> Path:
    return REPORTS_DIR / f"chart_{conversation_id}.html"


def existing_report_path(chart_name: str) -> Path | None:
    if not CHART_PATTERN.fullmatch(chart_name):
        return None
    path = REPORTS_DIR / chart_name
    return path if path.is_file() else None
