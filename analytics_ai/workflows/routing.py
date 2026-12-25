from typing import Literal

from analytics_ai.states.agentstate_schema import AgentState

MAX_RETRIES = 3
NextAgent = Literal["analyst", "requirement", "stop"]
ResultValidationRoute = Literal["accept", "repair", "stop"]
MAX_RESULT_REPAIRS = 1


def check_query(state: AgentState) -> NextAgent:
    if state["is_valid"]:
        return "analyst"

    return "requirement" if state["retry_count"] < MAX_RETRIES else "stop"


def route_result_validation(
    is_valid: bool,
    repair_count: int,
) -> ResultValidationRoute:
    if is_valid:
        return "accept"
    return "repair" if repair_count < MAX_RESULT_REPAIRS else "stop"