from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
