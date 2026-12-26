"""OpenAI Responses API adapter (``/v1/responses``).

Stateless by design: every request carries the whole conversation as ``input``
items and ``store`` is pinned to ``False``. Nothing depends on server-side
response objects, so the adapter behaves the same against OpenAI, Azure-style
proxies and the OpenAI-compatible vendors that implement ``/responses``
without conversation storage.

Two shapes differ from Chat Completions and are the reason this adapter exists:

- tool results travel as ``function_call_output`` items whose ``output`` may be
  a list of ``input_text`` / ``input_image`` / ``input_file`` parts, so a tool
  can hand an image back to the model directly;
- tool calls are separate ``function_call`` items rather than fields on an
  assistant message, and text arrives as ``output_text`` parts.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import aclosing
from typing import Any, Literal, cast, get_args

import openai
from amrita_sense.logging import debug_log
from typing_extensions import override

from amrita_core.adapters._response import collect_response, enrich, observe
from amrita_core.base.adapter import (
    AGENTIC_RETURNING,
    COMPLETION_RETURNING,
    FeatureFlag,
    ModelAdapter,
)
from amrita_core.config import AmritaConfig
from amrita_core.contents import MessageMetadataPayload, MessageWithMetadata
from amrita_core.exceptions import (
    AdapterResponseError,
    normalize_adapter_errors,
)
from amrita_core.metrics import mark_output
from amrita_core.tools.models import ToolChoice, ToolFunctionSchema
from amrita_core.types import (
    EmbeddingChunk,
    Function,
    ModelConfig,
    ModelInfo,
    ModelPreset,
    ToolCall,
    UniResponse,
    UniResponseUsage,
)
from amrita_core.types.preset import resolve_max_output
from amrita_core.types.response import (
    STOP_REASON,
    Annotation,
    Citation,
    ImageOutput,
    ReasoningOutput,
    RefusalOutput,
    RequestMetadata,
    ResponseItem,
    ResponseLogProbs,
    ResponseSafety,
    ResponseStatus,
    ServerToolCallOutput,
    ServerToolResultOutput,
    TextOutput,
    TokenLogprob,
    ToolCallOutput,
    UnknownOutput,
)
from amrita_core.types.tool import block_label_of_type, degraded_block_note
from amrita_core.utils import model_dump

# For Responses `input_image` detail levels, `original` isn't accepted by every vendor, so it's forwarded only when requested.
_IMAGE_DETAILS = {"auto", "low", "high", "original"}


def _content_parts(content: Any, *, assistant: bool = False) -> list[dict[str, Any]]:
    """Convert internal content into Responses content parts.

    ``assistant`` messages use ``output_text``; every other role uses
    ``input_text``. Non-text blocks the assistant turn cannot carry (images in a
    historical answer) fall back to the same placeholder wording the gateway
    uses, so the model is told what is missing instead of reading a silently
    shortened answer.
    """
    text_type = "output_text" if assistant else "input_text"
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": text_type, "text": content}] if content else []
    parts: list[dict[str, Any]] = []
    for item in content:
        if isinstance(item, str):
            parts.append({"type": text_type, "text": item})
            continue
        item_type = item.get("type") if isinstance(item, dict) else None
        if item_type == "text":
            parts.append({"type": text_type, "text": str(item.get("text") or "")})
        elif item_type == "image_url" and not assistant:
            raw = item.get("image_url")
            if isinstance(raw, dict):
                url, detail = raw.get("url"), raw.get("detail")
            else:
                url, detail = raw, None
            if url:
                image_part: dict[str, Any] = {
                    "type": "input_image",
                    "image_url": str(url),
                }
                if isinstance(detail, str) and detail in _IMAGE_DETAILS:
                    image_part["detail"] = detail
                parts.append(image_part)
        elif item_type == "file" and not assistant:
            raw = item.get("file")
            file_part: dict[str, Any] | None = None
            if isinstance(raw, dict):
                if raw.get("file_id"):
                    file_part = {"type": "input_file", "file_id": str(raw["file_id"])}
                elif raw.get("file_data"):
                    file_part = {
                        "type": "input_file",
                        "file_data": str(raw["file_data"]),
                    }
                    if filename := raw.get("filename"):
                        file_part["filename"] = str(filename)
            if file_part is not None:
                parts.append(file_part)
        else:
            parts.append(
                {
                    "type": text_type,
                    "text": degraded_block_note(block_label_of_type(str(item_type))),
                }
            )
    return parts or ([] if assistant else [{"type": text_type, "text": ""}])


def _reasoning_items_from(signature: str | None) -> list[dict[str, Any]]:
    """Read back the reasoning items stored on an assistant message.

    Some providers reject a follow-up whose earlier tool-calling turn lacks the
    reasoning items that produced it, even when thinking looks off.
    The items cannot be rebuilt from the text alone — they carry an ``id`` and
    ``encrypted_content`` — so the adapter parks them on ``reasoning_signature``
    (a string field every adapter may use for round-trip state) and replays them
    verbatim. A plain Anthropic signature is not JSON, so it is ignored here.
    """
    if not signature or not signature.startswith("{"):
        return []
    try:
        payload = json.loads(signature)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict) or payload.get("provider") != "openai-responses":
        return []
    items = payload.get("items")
    return items if isinstance(items, list) else []


def _reasoning_signature(items: list[dict[str, Any]]) -> str | None:
    """Serialize reasoning items for the next turn, or ``None`` if none arrived."""
    if not items:
        return None
    return json.dumps(
        {"provider": "openai-responses", "items": items}, ensure_ascii=False
    )


def _to_input_items(messages: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate the internal message list into Responses ``input`` items.

    Order matters: a historical assistant turn becomes its ``message`` item (when
    it has text) followed by one ``function_call`` item per call, and each tool
    result becomes a ``function_call_output`` keyed by ``call_id``. Splitting the
    calls out of the message is what lets the pairing survive a round trip.
    """
    items: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if role == "tool":
            output: str | list[dict[str, Any]]
            if content is None:
                output = ""
            elif isinstance(content, str):
                output = content
            else:
                output = _content_parts(content)
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": msg.get("tool_call_id", ""),
                    "output": output,
                }
            )
        elif role == "assistant":
            for stored in _reasoning_items_from(msg.get("reasoning_signature")):
                item: dict[str, Any] = {
                    "type": "reasoning",
                    "id": stored.get("id", ""),
                    "summary": [],
                }
                if stored.get("text"):
                    item["content"] = [
                        {"type": "reasoning_text", "text": stored["text"]}
                    ]
                if stored.get("encrypted_content"):
                    item["encrypted_content"] = stored["encrypted_content"]
                items.append(item)
            parts = _content_parts(content, assistant=True)
            if parts:
                items.append({"type": "message", "role": "assistant", "content": parts})
            for raw_call in msg.get("tool_calls") or []:
                call = raw_call if isinstance(raw_call, dict) else raw_call.model_dump()
                function = call.get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": call.get("id", ""),
                        "name": function.get("name", ""),
                        "arguments": function.get("arguments", "") or "{}",
                    }
                )
        elif role in ("system", "user", "developer"):
            items.append(
                {
                    "type": "message",
                    "role": role,
                    "content": _content_parts(content),
                }
            )
    return items


def _to_tools(
    tools: Sequence[ToolFunctionSchema | dict[str, Any]],
) -> list[dict[str, Any]]:
    """Flatten the internal tool schema into the Responses tool shape.

    Responses keeps ``name`` / ``parameters`` at the top level of the tool
    object; the nested ``function`` object is the Chat Completions shape and is
    rejected outright.
    """
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if isinstance(tool, dict):
            # Explicit Responses-native hosted tools do not have a function schema.
            if tool.get("type") not in (
                "image_generation",
                "web_search",
                "web_search_preview",
                "file_search",
                "code_interpreter",
                "mcp",
            ):
                raise ValueError(
                    "Expected a hosted Responses tool or ToolFunctionSchema"
                )
            converted.append(dict(tool))
            continue
        function = tool.function
        converted.append(
            {
                "type": "function",
                "name": function.name,
                "description": function.description,
                "parameters": function.parameters.model_dump(exclude_none=True),
                "strict": tool.strict,
            }
        )
    return converted


def _to_tool_choice(choice: ToolChoice | None) -> Any:
    """Translate the internal tool choice into the Responses shape."""
    if choice is None or choice == "auto":
        return "auto"
    if choice in ("none", "required"):
        return choice
    if isinstance(choice, ToolFunctionSchema):
        return {"type": "function", "name": choice.function.name}
    raise ValueError(f"Invalid tool choice: {choice!r}")


def _fields(value: Any) -> dict[str, Any]:
    """Unwrap SDK models and compatible endpoints returning plain objects."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    return {k: v for k, v in vars(value).items() if not k.startswith("_")}


def _usage(usage: Any) -> UniResponseUsage | None:
    if usage is None:
        return None
    raw = _fields(usage)
    inputs = _fields(raw.get("input_tokens_details"))
    outputs = _fields(raw.get("output_tokens_details"))
    prompt, completion = raw.get("input_tokens"), raw.get("output_tokens")
    total = raw.get("total_tokens")
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    return UniResponseUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cache_hit=inputs.get("cached_tokens"),
        cache_miss=inputs.get("cache_miss_tokens"),
        reasoning_tokens=outputs.get("reasoning_tokens"),
        audio_input_tokens=inputs.get("audio_tokens"),
        audio_output_tokens=outputs.get("audio_tokens"),
        image_input_tokens=inputs.get("image_tokens"),
        image_output_tokens=outputs.get("image_tokens"),
        accepted_prediction_tokens=outputs.get("accepted_prediction_tokens"),
        rejected_prediction_tokens=outputs.get("rejected_prediction_tokens"),
        server_tool_usage=raw.get("server_tool_usage"),
        details={"input_tokens_details": inputs, "output_tokens_details": outputs},
    )


def _metadata(
    response: Any,
    items: list[ResponseItem],
    preset: ModelPreset,
    request_id: str | None,
) -> RequestMetadata:
    status = getattr(response, "status", None)
    incomplete = _fields(getattr(response, "incomplete_details", None))
    raw_reason = incomplete.get("reason") or getattr(response, "finish_reason", None)
    reason: STOP_REASON | None = None
    if raw_reason in ("max_output_tokens", "max_tokens", "length"):
        reason = "max_tokens"
    elif raw_reason == "content_filter":
        reason = "content_filter"
    elif status == "incomplete":
        reason = "other" if raw_reason else None
    elif any(isinstance(item, ToolCallOutput) for item in items):
        reason = "tool_use"
    elif any(isinstance(item, RefusalOutput) for item in items):
        reason = "refusal"
    elif raw_reason and raw_reason not in ("stop", "end_turn"):
        reason = "other"
    elif status == "completed" or raw_reason:
        reason = "end_turn"
    return RequestMetadata(
        model=getattr(response, "model", None) or preset.model,
        requested_model=preset.model,
        adapter="openai-responses",
        preset_name=preset.name,
        provider=getattr(response, "provider", None) or preset.provider,
        model_version=getattr(response, "model_version", None),
        original_request_id=request_id or getattr(response, "_request_id", None),
        response_id=getattr(response, "id", None),
        previous_response_id=getattr(response, "previous_response_id", None),
        service_tier=getattr(response, "service_tier", None),
        system_fingerprint=getattr(response, "system_fingerprint", None),
        created_at=getattr(response, "created_at", None),
        completed_at=getattr(response, "completed_at", None),
        status=status
        if status in get_args(ResponseStatus)
        else ("other" if status else None),
        stop_reason=reason,
        raw_stop_reason=raw_reason,
        incomplete_details=incomplete or None,
        provider_metadata=_fields(getattr(response, "metadata", None)),
    )


def _text_output(part: dict[str, Any], item_id: str | None) -> TextOutput:
    citations: list[Citation] = []
    annotations: list[Annotation] = []
    for value in part.get("annotations") or []:
        data = _fields(value)
        kind = data.get("type", "unknown")
        start, end = data.get("start_index"), data.get("end_index")
        annotations.append(
            Annotation(type=kind, start_index=start, end_index=end, metadata=data)
        )
        if kind.endswith("_citation"):
            citations.append(
                Citation(
                    type=kind,
                    start_index=start,
                    end_index=end,
                    title=data.get("title") or data.get("filename"),
                    url=data.get("url"),
                    file_id=data.get("file_id"),
                    metadata=data,
                )
            )
    return TextOutput(
        id=item_id,
        text=part.get("text") or "",
        citations=citations or None,
        annotations=annotations or None,
    )


def _image(data: dict[str, Any]) -> ImageOutput:
    fmt = data.get("output_format")
    width, _, height = (data.get("size") or "").partition("x")
    return ImageOutput(
        id=data.get("id"),
        data=data["result"],
        mime_type=("image/svg+xml" if fmt == "svg" else f"image/{fmt}")
        if fmt
        else None,
        width=int(width) if width.isdecimal() else None,
        height=int(height) if height.isdecimal() else None,
        revised_prompt=data.get("revised_prompt"),
        metadata={
            key: data[key]
            for key in ("status", "background", "quality", "action")
            if key in data
        },
    )


_SERVER_TOOLS = {
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "mcp_call",
    "mcp_list_tools",
    "tool_search_call",
    "image_generation_call",
}


def _output_items(
    output: Iterable[Any],
) -> tuple[list[ResponseItem], list[TokenLogprob]]:
    """Keep wire order. Only function_call items are executable by Core."""
    items: list[ResponseItem] = []
    logprobs: list[TokenLogprob] = []
    for item in output:
        data = _fields(item)
        kind, item_id = data.get("type", "unknown"), data.get("id")
        if kind == "message":
            for value in data.get("content") or []:
                part = _fields(value)
                part_type = part.get("type", "unknown")
                if part_type == "output_text":
                    items.append(_text_output(part, item_id))
                    logprobs.extend(
                        TokenLogprob.model_validate(_fields(p))
                        for p in part.get("logprobs") or []
                    )
                elif part_type == "refusal":
                    items.append(
                        RefusalOutput(id=item_id, text=part.get("refusal") or "")
                    )
                else:
                    items.append(
                        UnknownOutput(id=item_id, original_type=part_type, data=part)
                    )
        elif kind == "function_call":
            call = ToolCall(
                id=data.get("call_id") or item_id or f"call_{len(items)}",
                type="function",
                function=Function(
                    name=data.get("name") or "", arguments=data.get("arguments") or "{}"
                ),
            )
            items.append(ToolCallOutput(id=item_id, tool_call=call))
        elif kind == "reasoning":
            text = "".join(
                _fields(p).get("text") or "" for p in data.get("content") or []
            )
            summary = "".join(
                _fields(p).get("text") or "" for p in data.get("summary") or []
            )
            items.append(
                ReasoningOutput(
                    id=item_id,
                    text=text or None,
                    summary=summary or None,
                    encrypted_content=data.get("encrypted_content"),
                )
            )
        elif kind == "image_generation_call" and data.get("result"):
            items.append(_image(data))
        elif kind in _SERVER_TOOLS:
            call_id = data.get("call_id") or item_id or f"server_{len(items)}"
            name = data.get("name") or kind
            arguments = data.get("arguments") or data.get("action") or data.get("code")
            if "queries" in data:
                arguments = {"queries": data["queries"]}
            items.append(
                ServerToolCallOutput(
                    id=item_id,
                    call_id=call_id,
                    name=name,
                    status=data.get("status"),
                    arguments=arguments,
                    metadata={"type": kind},
                )
            )
            items.extend(
                ServerToolResultOutput(
                    call_id=call_id,
                    name=name,
                    result=data[key],
                    status=data.get("status"),
                    metadata={"type": key},
                )
                for key in ("output", "outputs", "results", "tools", "error")
                if data.get(key) is not None
            )
        else:
            items.append(UnknownOutput(id=item_id, original_type=kind, data=data))
    return items, logprobs


def _replay(items: list[ResponseItem]) -> list[dict[str, Any]]:
    return [
        {
            "id": item.id or "",
            "encrypted_content": item.encrypted_content,
            "text": item.text or item.summary or "",
        }
        for item in items
        if isinstance(item, ReasoningOutput)
    ]


def _parse_output(
    output: Iterable[Any],
) -> tuple[str, str, list[ToolCall], list[dict[str, Any]]]:
    """Compatibility view of the ordered response."""
    items, _ = _output_items(output)
    projection = UniResponse(content=None, tool_calls=None, output_items=items)
    return (
        projection.content or "",
        projection.reasoning_content or "",
        projection.tool_calls or [],
        _replay(items),
    )


def _final_response(
    response: Any,
    output: Iterable[Any],
    preset: ModelPreset,
    *,
    stream: bool,
    request_id: str | None = None,
    legacy: bool = False,
) -> UniResponse:
    items, logprobs = _output_items(output)
    meta = _metadata(response, items, preset, request_id)
    result: UniResponse = UniResponse(
        content=None,
        tool_calls=None,
        output_items=items,
        reasoning_signature=_reasoning_signature(_replay(items)),
        usage=_usage(getattr(response, "usage", None)),
        metadata=meta,
        logprobs=ResponseLogProbs(content=logprobs) if logprobs else None,
        safety=ResponseSafety(blocked=True, block_reason=meta.raw_stop_reason)
        if meta.stop_reason == "content_filter"
        else None,
    )
    if not legacy and result.content is None:
        result.content = ""
    return enrich(result, response, stream=stream)


class _StreamOutput:
    """Assemble deltas when a compatible endpoint omits the terminal snapshot."""

    def __init__(self) -> None:
        self.slots: dict[int, dict[str, Any]] = {}
        self.indices: dict[str, int] = {}

    def feed(self, event: Any) -> None:
        event_type = event.type
        snapshot = _fields(getattr(event, "item", None))
        item_id = snapshot.get("id") or getattr(event, "item_id", None)
        index = getattr(event, "output_index", None)
        if index is None:
            # Some compatible endpoints omit both the item id and index on text deltas.
            key = item_id or event_type
            index = self.indices.setdefault(key, len(self.slots))
        elif item_id:
            self.indices[item_id] = index
        if event_type in ("response.output_item.added", "response.output_item.done"):
            if snapshot.get("type") == "image_generation_call" and snapshot.get(
                "result"
            ):
                mark_output()
            self.slots[index] = snapshot
            return
        if event_type == "response.image_generation_call.partial_image":
            if image := getattr(event, "partial_image_b64", None):
                mark_output()
                slot = self.slots.setdefault(
                    index, {"type": "image_generation_call", "id": item_id}
                )
                slot.update(
                    result=image,
                    output_format=getattr(event, "output_format", None),
                    size=getattr(event, "size", None),
                )
            return
        delta = getattr(event, "delta", None)
        if not delta:
            return
        mark_output()
        if event_type == "response.function_call_arguments.delta":
            slot = self.slots.setdefault(
                index, {"type": "function_call", "id": item_id}
            )
            slot["arguments"] = (slot.get("arguments") or "") + delta
        elif event_type in (
            "response.reasoning_summary_text.delta",
            "response.reasoning_text.delta",
        ):
            slot = self.slots.setdefault(index, {"type": "reasoning", "id": item_id})
            key = "summary" if "summary" in event_type else "content"
            if not slot.get(key):
                slot[key] = [{"text": ""}]
            slot[key][-1]["text"] += delta
        elif event_type in ("response.output_text.delta", "response.refusal.delta"):
            slot = self.slots.setdefault(index, {"type": "message", "id": item_id})
            parts = slot.setdefault("content", [])
            position = getattr(event, "content_index", 0)
            refusal = event_type == "response.refusal.delta"
            while len(parts) <= position:
                parts.append({"type": "refusal" if refusal else "output_text"})
            part = parts[position]
            key = "refusal" if refusal else "text"
            part[key] = (part.get(key) or "") + delta
            if probs := getattr(event, "logprobs", None):
                part.setdefault("logprobs", []).extend(probs)

    def output(self, response: Any) -> Iterable[Any]:
        # A terminal snapshot is authoritative, never append it to previously emitted items.
        return getattr(response, "output", None) or [
            self.slots[i] for i in sorted(self.slots)
        ]


class OpenAIResponsesAdapter(ModelAdapter):
    """Adapter for the OpenAI Responses API, in stateless mode.

    Text, tool calls and multimodal tool results all ride the same request: the
    adapter declares ``tool_result_multimodal`` so the gateway never degrades a
    tool's image into a placeholder, and ``agentic_call`` so the agent loop can
    stream text while the calls are assembled.
    """

    __override__ = True
    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=True,
        fetch_models=True,
        output_modalities=frozenset({"text", "image"}),
    )

    def _client(self) -> openai.AsyncOpenAI:
        config: AmritaConfig = self.config
        preset: ModelPreset = self.preset
        return openai.AsyncOpenAI(
            base_url=preset.base_url,
            api_key=preset.api_key,
            timeout=config.llm.llm_timeout,
            max_retries=config.llm.max_retries,
        )

    def _request_kwargs(
        self,
        messages: Iterable[Any],
        tools: Sequence[ToolFunctionSchema] | None,
        tool_choice: ToolChoice | None,
        stream: bool,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Assemble one stateless request body.

        ``store=False`` and the absence of ``previous_response_id`` are the two
        invariants of stateless mode: the server keeps nothing between turns, so
        a retry or a preset fallback cannot resume someone else's conversation.
        """
        preset: ModelPreset = self.preset
        preset_config: ModelConfig = preset.config
        config: AmritaConfig = self.config

        request: dict[str, Any] = {
            "model": preset.model,
            "input": _to_input_items(model_dump(messages)),
            "max_output_tokens": resolve_max_output(preset, config),
            "top_p": preset_config.top_p,
            "temperature": preset_config.temperature,
            "stream": stream,
            "store": False,
        }
        if tools:
            request["tools"] = _to_tools(tools)
            request["tool_choice"] = _to_tool_choice(tool_choice)
        if preset.thinking_config is not None:
            reasoning: dict[str, str] = {}
            if preset.thinking_config.thinking_type == "disabled":
                # Responses turns thinking off via effort=none; an absent field keeps the default.
                reasoning["effort"] = "none"
            elif preset.thinking_config.thinking_type == "enabled":
                reasoning["effort"] = str(
                    preset.thinking_config.thinking_effort or "high"
                )
            elif preset.thinking_config.thinking_effort:
                reasoning["effort"] = str(preset.thinking_config.thinking_effort)
            if preset.thinking_config.enable_thinking:
                reasoning.setdefault("summary", "auto")
            if reasoning:
                request["reasoning"] = reasoning
        request.update(kwargs)
        return request

    @override
    @normalize_adapter_errors("openai-responses")
    @collect_response
    async def call_api(
        self,
        messages: Iterable,
        stop: str | list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[COMPLETION_RETURNING, None]:
        """Plain text generation; the Responses API has no stop-sequence field."""
        async with aclosing(self._generate(messages, **kwargs)) as source:
            async for chunk in source:
                yield cast(COMPLETION_RETURNING, chunk)

    @override
    @normalize_adapter_errors("openai-responses")
    @collect_response
    async def agentic_call_api(
        self,
        messages: Iterable,
        tools: list[ToolFunctionSchema] | None = None,
        tool_choice: ToolChoice | None = None,
        stop: str | list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
        """Stream text and assemble tool calls from the same request."""
        async with aclosing(
            self._generate(messages, tools=tools, tool_choice=tool_choice, **kwargs)
        ) as source:
            async for chunk in source:
                yield chunk

    @override
    @normalize_adapter_errors("openai-responses")
    @collect_response
    async def call_tools(
        self,
        messages: Iterable,
        tools: list,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> UniResponse[str | None, list[ToolCall] | None]:
        """Non-streaming tool round, used by the legacy calling path."""
        client = self._client()
        request = self._request_kwargs(
            messages, tools, tool_choice, stream=False, **kwargs
        )
        response = await client.responses.create(**request)
        return _final_response(
            response, response.output, self.preset, stream=False, legacy=True
        )

    @override
    async def call_embed(
        self, texts: Sequence[str], **kwargs: Any
    ) -> Sequence[EmbeddingChunk]:
        """The Responses API exposes no embedding endpoint."""
        raise NotImplementedError(
            "OpenAIResponsesAdapter does not support embeddings; use an"
            " `openai` or `anthropic` preset for `embed` work."
        )

    async def _generate(
        self,
        messages: Iterable,
        tools: Sequence[ToolFunctionSchema] | None = None,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
        """Run one request and yield text deltas plus the trailing ``UniResponse``."""
        preset: ModelPreset = self.preset
        client = self._client()
        stream = bool(preset.config.stream)
        request = self._request_kwargs(
            messages, tools, tool_choice, stream=stream, **kwargs
        )

        raw = await client.responses.create(**request)
        if stream:
            state = _StreamOutput()
            response = None
            async with raw:
                headers = getattr(getattr(raw, "response", None), "headers", {})
                async for event in raw:
                    observe(event)
                    kind = event.type
                    if kind in ("response.failed", "error"):
                        error = getattr(
                            getattr(event, "response", None), "error", None
                        ) or getattr(event, "message", None)
                        raise AdapterResponseError(
                            f"Responses API reported a failure: {error}"
                        )
                    if kind in ("response.completed", "response.incomplete"):
                        response = event.response
                        continue
                    state.feed(event)
                    delta = getattr(event, "delta", None)
                    if delta and kind == "response.output_text.delta":
                        debug_log(delta)
                        yield delta
                    elif delta and kind in (
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.delta",
                    ):
                        yield MessageWithMetadata(
                            content=delta,
                            metadata=MessageMetadataPayload(
                                type="reasoning_chunk", extra_type="cot_chunk"
                            ),
                        )
            yield _final_response(
                response,
                state.output(response),
                preset,
                stream=True,
                request_id=headers.get("x-request-id"),
            )
        else:
            final = _final_response(raw, raw.output, preset, stream=False)
            if final.reasoning_content:
                yield MessageWithMetadata(
                    content=final.reasoning_content,
                    metadata=MessageMetadataPayload(
                        type="reasoning_chunk", extra_type="cot_chunk"
                    ),
                )
            if final.content:
                debug_log(final.content)
                yield final.content
            yield final

    @classmethod
    @normalize_adapter_errors("openai-responses")
    async def fetch_models(cls, preset: ModelPreset) -> list[ModelInfo]:
        """List the models the endpoint advertises on ``/models``."""
        client = openai.AsyncOpenAI(
            base_url=preset.base_url,
            api_key=preset.api_key,
        )
        page = await client.models.list()
        return [ModelInfo.model_validate(item.model_dump()) for item in page.data]

    @staticmethod
    def get_adapter_protocol() -> str:
        return "openai-responses"

    @staticmethod
    def get_type() -> Literal["text-gen"]:
        return "text-gen"


__all__ = ["OpenAIResponsesAdapter"]
