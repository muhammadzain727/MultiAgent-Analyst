from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app.api.schemas import AnswerResponse, AskRequest, ClarificationResponse
from app.services.analytics_workflow import process_ask
from app.utils import report_files

router = APIRouter()


@router.post(
    "/ask",
    response_model=ClarificationResponse | AnswerResponse,
    response_model_exclude_none=True,
)
async def ask(
    request: Request,
    body: AskRequest,
) -> ClarificationResponse | AnswerResponse:
    asked_process = await process_ask(request, body)
    return asked_process


@router.get("/charts/{chart_name}", name="get_chart")
def get_chart(chart_name: str) -> FileResponse:
    chart_path = report_files.existing_report_path(chart_name)
    if chart_path is None:
        raise HTTPException(status_code=404, detail="Chart not found.")
    return FileResponse(
        chart_path,
        media_type="text/html",
        headers={
            "Content-Security-Policy": (
                "sandbox allow-scripts; default-src 'none'; "
                "script-src 'unsafe-inline' 'unsafe-eval'; "
                "style-src 'unsafe-inline'; img-src data: blob:; font-src data:"
            ),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
    )
