"""Same-tier fallback policy for durable chat model calls, not transport retries."""

from typing import Any

from fastapi import HTTPException
from pydantic import TypeAdapter

from lumen.models.chat_contracts import ChatFeatureOptions, UserInputPart
from lumen.models.chat_runs import ChatRun
from lumen.services import context_manager, provider_metadata
from lumen.services.provider_errors import (
    APIConnectionError,
    InternalServerError,
    NotFoundError,
    RateLimitError,
    Timeout,
)
from lumen.services.providers.errors import ProviderSubscriptionError

_INPUT_PARTS = TypeAdapter(list[UserInputPart])
_MEDIA_TYPES = {
    "image": "image", "image_url": "image", "input_image": "image",
    "audio": "audio", "audio_url": "audio", "input_audio": "audio",
    "document": "pdf", "file": "pdf", "input_file": "pdf",
}


def failure_reason(error: Exception) -> str | None:
    """Only typed infrastructure failures can cross the output barrier."""
    if isinstance(error, (Timeout, TimeoutError)):
        return "timeout"
    if isinstance(error, RateLimitError):
        return "rate_limited"
    if isinstance(error, NotFoundError):
        return "model_unavailable"
    if type(error) is APIConnectionError or isinstance(error, ConnectionError):
        return "provider_unavailable"
    if isinstance(error, InternalServerError) and 500 <= error.status_code < 600:
        return "provider_unavailable"
    if isinstance(error, ProviderSubscriptionError):
        if error.code == "subscription_rate_limited":
            return "rate_limited"
        if error.fallback_eligible:
            return "provider_unavailable"
    return None


def candidate_snapshot(
    run: ChatRun, payload: dict[str, Any], route: dict, *, messages: list[dict], tool_schemas: list[dict],
) -> dict | None:
    """Use the native admission gates again, including the actual post-context payload."""
    from lumen.services import chat_admission

    primary = run.capability_snapshot
    features_raw = primary["effective_features"]
    features = ChatFeatureOptions.model_validate(features_raw)
    caps = route.get("capabilities") or {}
    if (tool_schemas or any(message.get("tool_calls") for message in messages)) and not caps.get("function_calling"):
        return None

    def media_matches(content: object) -> bool:
        if isinstance(content, list):
            return all(media_matches(part) for part in content)
        if not isinstance(content, dict):
            return True
        modality = _MEDIA_TYPES.get(content.get("type"))
        return (modality is None or modality in (caps.get("input_modalities") or ())) and media_matches(
            content.get("content"),
        )

    # Provider-native compaction blocks are opaque and cannot be replayed on a different route.
    if any(message.get("compaction_blocks") or not media_matches(message) for message in messages):
        return None
    max_tokens = payload.get("max_tokens")
    temperature = payload.get("temperature")
    if route.get("provider_type") == "chatgpt":
        if not (primary.get("provider_request_defaults") or {}).get("omit_output_budget"):
            return None
        route = {**route, "provider_request_defaults": {"omit_output_budget": True, "omit_sampling": True}}
    window = caps.get("context_limit")
    if type(window) is not int or window <= 0:
        return None
    budget = context_manager.ContextBudget(window, max_tokens or 0, max_input_tokens=caps.get("max_input_tokens"))
    count = provider_metadata.count_context_tokens(route["model_name"], messages, tool_schemas)
    if budget.input_budget <= 0 or count.tokens is None or count.tokens > budget.input_budget:
        return None
    try:
        parts = _INPUT_PARTS.validate_python(payload.get("input_parts", []))
        effort = chat_admission._validated_reasoning_effort(payload.get("reasoning_effort") or "auto", route)
        chat_admission._validate_tool_reasoning_compatibility(effort, route, features)
        chat_admission._require_execution_capability(
            features, route, parts=parts, feature_routes=primary.get("feature_routes"),
            domain_paid=run.payer_domain_id is not None,
        )
        snapshot, pricing = chat_admission._run_snapshots(
            route, {"web_search": features_raw["web_search"]}, parts=parts,
        )
    except HTTPException:
        return None
    defaults = snapshot["provider_request_defaults"]
    return {
        "route": snapshot,
        "pricing": {**pricing, "chat_credit_per_usd": run.pricing_snapshot["chat_credit_per_usd"]},
        "max_tokens": None if defaults.get("omit_output_budget") else max_tokens,
        "temperature": None if defaults.get("omit_sampling") else temperature,
    }
