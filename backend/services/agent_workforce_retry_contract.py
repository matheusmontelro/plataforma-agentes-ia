"""Structured retry contract for AgentWorkforce conversation runs."""

from __future__ import annotations

from typing import Any, Dict, Iterator, Optional, Tuple


CONVERSATION_RUN_LOCK_RETRY_REASON = "conversation_run_lock_unavailable"
AGENT_WORKFORCE_OUTBOX_VARIABLE_KEY = "_agent_workforce_outbox"
AGENT_WORKFORCE_MEMORY_PAYLOAD_KEY = "_agent_workforce_memory_payload"
AGENT_WORKFORCE_FLOW_QUEUE = "flow_execution_queue"
AGENT_DYNAMIC_FOLLOWUP_QUEUE = "agent_dynamic_followup_queue"
AGENT_WORKFORCE_FLOW_SOFT_TIME_LIMIT_SECONDS = 120
AGENT_WORKFORCE_FLOW_TIME_LIMIT_SECONDS = 180
WAHA_INBOUND_SOFT_TIME_LIMIT_SECONDS = 90
WAHA_INBOUND_TIME_LIMIT_SECONDS = 120
AGENT_WORKFORCE_LLM_HTTP_TIMEOUT_SECONDS = 90


def is_conversation_run_lock_retry(result: Any) -> bool:
    """Return whether a result is the one safe pre-delivery retry condition."""

    return bool(
        isinstance(result, dict)
        and result.get("retryable") is True
        and result.get("retry_reason") == CONVERSATION_RUN_LOCK_RETRY_REASON
        and result.get("retry_safe_pre_sdk") is True
    )


def iter_flow_result_payloads(
    flow_result: Any,
) -> Iterator[Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]:
    """Yield the root payload and nested node result payloads."""

    if not isinstance(flow_result, dict):
        return
    yield None, flow_result
    execution_log = flow_result.get("execution_log")
    for entry in execution_log if isinstance(execution_log, list) else []:
        if not isinstance(entry, dict):
            continue
        result = entry.get("result")
        if isinstance(result, dict):
            yield entry, result


def find_conversation_run_lock_retry(
    flow_result: Any,
) -> Optional[Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]:
    """Find the exact retryable failure inside a FlowExecutor result."""

    for entry, result in iter_flow_result_payloads(flow_result):
        if is_conversation_run_lock_retry(result):
            return entry, result
    return None
