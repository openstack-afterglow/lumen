"""Provable upper bound of one provider call's input tokens, read only from the request.

Used to size a credit hold on routes without a bounded catalog contract (Claude, Gemini, compatible
servers). ``None`` means "no proof": the caller then holds the whole model context. Usage above a hold
cannot settle, so every rule here must stay an upper bound and anything unknown must return ``None``.

Sources: https://platform.claude.com/docs/en/build-with-claude/vision#evaluate-image-size,
.../agents-and-tools/tool-use/overview#pricing, .../build-with-claude/compaction-threshold and
https://ai.google.dev/gemini-api/docs/tokens#images, .../media-resolution.
"""

from __future__ import annotations

import base64
import io
import json
from math import ceil
from typing import Any

# A token is never shorter than one UTF-8 byte, so serialized size bounds text. The allowance covers the
# per-request, per-message and per-tool wrapping a provider adds (Claude's tool prompt is under 600 tokens).
_FRAMING_TOKENS = 4_096
_ITEM_TOKENS = 16

# Content blocks whose size is fully visible in the request JSON.
_TEXT_TYPES = frozenset({
    "text", "input_text", "output_text", "tool_use", "tool_result", "tool_call", "function", "function_call",
    "function_call_output", "custom", "custom_tool_call", "custom_tool_call_output", "thinking", "redacted_thinking",
    "reasoning", "summary_text", "reasoning_text", "refusal", "json_schema", "json_object", "auto", "any", "none",
    "required", "tool", "ephemeral", "enabled", "disabled", "adaptive", "tokens", "search_result", "compaction",
})
# JSON written by the caller for its own tools: a "type" inside is data, never a content block.
_SCHEMA_KEYS = frozenset({"input_schema", "parameters", "schema", "parametersJsonSchema", "responseSchema",
                          "responseJsonSchema"})
_CALLER_JSON = {"tool_use": "input"}
_GEMINI_CALLS = frozenset({"functionCall", "functionResponse"})

# Anthropic-defined client tools expand to a fixed prompt of 244-974 tokens each.
_ANTHROPIC_TOOL_PREFIXES = ("bash_", "text_editor_", "memory_")
_ANTHROPIC_TOOL_TOKENS = 2_048
_CLAUDE_MAX_IMAGE_TOKENS = 4_784  # high-resolution tier; the standard tier stops at 1,568
_GEMINI_MIN_IMAGE_TOKENS = 2_240  # largest media_resolution budget
_GEMINI_TILE_TOKENS = 258

_COMPACT_EDIT = "compact_20260112"
_COMPACT_DEFAULT_TRIGGER = 150_000
_CLEARING_EDITS = ("clear_tool_uses_", "clear_thinking_")  # only remove input

_IMAGE_HEADER_CHARS = 87_384  # 64 KiB of base64: enough for the size header without decoding the pixels


class _Unprovable(Exception):
    pass


def _dimensions(data: str) -> tuple[int, int] | None:
    from PIL import Image

    try:
        raw = base64.b64decode(data[:_IMAGE_HEADER_CHARS], validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
    except Exception:  # an unreadable header only costs the smaller figure
        return None
    return (width, height) if width > 0 and height > 0 else None


def _claude_image(data: str | None) -> int:
    size = _dimensions(data) if data else None
    if size is None:
        return _CLAUDE_MAX_IMAGE_TOKENS
    return min(_CLAUDE_MAX_IMAGE_TOKENS, ceil(size[0] / 28) * ceil(size[1] / 28))


def _gemini_image(data: str) -> int:
    size = _dimensions(data)
    if size is None:  # Gemini publishes no per-image maximum for tiled images
        raise _Unprovable
    # Tiles are never smaller than 256 px, so this covers every documented tiling and resolution setting.
    return max(_GEMINI_MIN_IMAGE_TOKENS, _GEMINI_TILE_TOKENS * ceil(size[0] / 256) * ceil(size[1] / 256))


def _wire_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8", errors="surrogatepass")) - 2


class _Proof:
    def __init__(self, provider_type: str | None, model_name: str):
        self.claude = provider_type == "anthropic" and "claude" in model_name.lower()
        self.gemini = provider_type == "gemini"
        self.measured_tokens = 0  # tokens the provider derives from non-text content
        self.excluded_bytes = 0  # serialized bytes that are pixels, not prompt text
        self.compact_trigger: int | None = None

    def _claude_block(self, item: dict, kind: str) -> list[Any]:
        """Account for one image; return what is left to inspect."""
        if kind == "image":
            source = item.get("source")
            if not isinstance(source, dict) or source.get("type") not in ("base64", "url", "file"):
                raise _Unprovable
            data = source.get("data") if source["type"] == "base64" else None
            rest = {key: value for key, value in item.items() if key not in ("type", "source")}
        else:
            url = item.get("image_url")
            data = url.get("url") if isinstance(url, dict) else url
            if not isinstance(data, str):
                raise _Unprovable
            data = data.partition(";base64,")[2] if data.startswith("data:") else None
            rest = {key: value for key, value in item.items() if key not in ("type", "image_url")}
        if isinstance(data, str):
            self.excluded_bytes += _wire_bytes(data)
        self.measured_tokens += _claude_image(data if isinstance(data, str) else None)
        return list(rest.values())

    def _document(self, item: dict) -> list[Any]:
        """Only inline text is countable; PDF text, URLs and file IDs are not visible in the request."""
        source = item.get("source")
        citations = item.get("citations")
        if not isinstance(source, dict) or isinstance(citations, dict) and citations.get("enabled"):
            raise _Unprovable  # citations split the document into marked chunks
        rest = [value for key, value in item.items() if key not in ("type", "source")]
        if source.get("type") == "text" and isinstance(source.get("data"), str):
            return rest
        if source.get("type") == "content":
            return [*rest, source.get("content")]
        raise _Unprovable

    def _edit(self, item: dict, kind: str) -> None:
        if kind.startswith(_CLEARING_EDITS):
            return
        trigger = item.get("trigger") or {"type": "input_tokens", "value": _COMPACT_DEFAULT_TRIGGER}
        value = trigger.get("value") if isinstance(trigger, dict) else None
        if type(value) is not int or trigger.get("type") != "input_tokens":
            raise _Unprovable
        self.compact_trigger = value if self.compact_trigger is None else min(value, self.compact_trigger)

    def visit(self, item: dict) -> list[Any]:
        if self.gemini and "inlineData" in item:
            data = (item["inlineData"] or {}).get("data")
            if not isinstance(data, str):
                raise _Unprovable
            self.measured_tokens += _gemini_image(data)
            self.excluded_bytes += _wire_bytes(data)
            return [value for key, value in item.items() if key != "inlineData"]
        kind = item.get("type")
        if isinstance(kind, str) and kind not in _TEXT_TYPES:
            if not self.claude:
                raise _Unprovable
            if kind in ("image", "image_url", "input_image"):
                return self._claude_block(item, kind)
            if kind == "document":
                return self._document(item)
            if kind == _COMPACT_EDIT or kind.startswith(_CLEARING_EDITS):
                self._edit(item, kind)
                return []
            if not kind.startswith(_ANTHROPIC_TOOL_PREFIXES):
                raise _Unprovable
            self.measured_tokens += _ANTHROPIC_TOOL_TOKENS
        elif kind == "search_result" and (item.get("citations") or {}).get("enabled"):
            raise _Unprovable
        skipped = _SCHEMA_KEYS | (_GEMINI_CALLS if self.gemini else frozenset())
        return [value for key, value in item.items()
                if key not in skipped and key != _CALLER_JSON.get(kind if isinstance(kind, str) else "")]


def input_token_bound(
    messages: list[dict], tools: list[dict] | None, options: dict | None, *,
    provider_type: str | None = None, model_name: str = "",
) -> int | None:
    """Upper bound of the call's billed input tokens, or ``None`` when the request does not prove one."""
    prompt = {"messages": messages, "tools": tools or [], "options": options or {}}
    proof = _Proof(provider_type, model_name)
    pending: list[Any] = [prompt]
    try:
        while pending:
            item = pending.pop()
            if isinstance(item, list):
                pending.extend(item)
            elif isinstance(item, dict):
                pending.extend(proof.visit(item))
        size = len(json.dumps(prompt, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8", errors="surrogatepass"))
    except (_Unprovable, AttributeError, TypeError, ValueError, RecursionError):
        return None
    bound = (size - proof.excluded_bytes + proof.measured_tokens + _FRAMING_TOKENS
             + _ITEM_TOKENS * (len(messages) + len(tools or ())))
    if proof.compact_trigger is not None and bound >= proof.compact_trigger:
        return None  # compaction could run and bill the prompt again
    return bound


def asks_one_hour_cache(*parts: Any) -> bool:
    """Whether any cache breakpoint asks for more than Claude's default 5-minute lifetime."""
    pending = list(parts)
    while pending:
        item = pending.pop()
        if isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, dict):
            control = item.get("cache_control")
            if isinstance(control, dict) and control.get("ttl") not in (None, "5m"):
                return True
            pending.extend(item.values())
    return False
