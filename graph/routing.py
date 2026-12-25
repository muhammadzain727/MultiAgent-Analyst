from typing import Literal

from states.agentstate_schema import AgentState

MAX_RETRIES = 3
NextAgent = Literal["analyst", "requirement", "stop"]


def check_query(state: AgentState) -> NextAgent:
    if state["is_valid"]:
        return "analyst"

    return "requirement" if state["retry_count"] < MAX_RETRIES else "stop"