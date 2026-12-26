import json
from collections.abc import AsyncGenerator, Iterable
from contextlib import aclosing
from typing import Any, cast, get_args
from urllib.parse import urlsplit

from amrita_sense.logging import logger
from pydantic import BaseModel, Field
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
from amrita_core.exceptions import normalize_adapter_errors
from amrita_core.metrics import mark_output
from amrita_core.tools.models import (
    FunctionParametersSchema,
    ToolChoice,
    ToolFunctionSchema,
)
from amrita_core.types import (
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
    Citation,
    FileOutput,
    ReasoningOutput,
    RefusalOutput,
    RequestMetadata,
    ResponseItem,
    ResponseSafety,
    ServerToolCallOutput,
    ServerToolResultOutput,
    TextOutput,
    ToolCallOutput,
    UnknownOutput,
)
from amrita_core.types.tool import block_label_of_type, degraded_block_note
from amrita_core.utils import model_dump


def _anthropic_usage(u: object) -> UniResponseUsage[int]:
    """Map Anthropic's usage onto the framework's usage model.

    Anthropic splits the prompt into three disjoint buckets: ``input_tokens``
    counts only the part that was neither written to nor read from the cache,
    ``cache_creation_input_tokens`` is the prefix just written, and
    ``cache_read_input_tokens`` is the prefix served from cache. The whole
    prompt is their sum, so taking ``input_tokens`` alone reports a cached
    conversation as nothing but its uncached tail - a few hundred tokens for a
    context of many thousands.
    """
    cache_creation = getattr(u, "cache_creation_input_tokens", None)
    cache_hit = getattr(u, "cache_read_input_tokens", None)
    prompt = (
        (getattr(u, "input_tokens", 0) or 0) + (cache_creation or 0) + (cache_hit or 0)
    )
    completion = getattr(u, "output_tokens", 0) or 0
    cache = _fields(getattr(u, "cache_creation", None))
    server = _fields(getattr(u, "server_tool_use", None))
    output_details = _fields(getattr(u, "output_tokens_details", None))
    geo = _string(getattr(u, "inference_geo", None))
    return UniResponseUsage[int](
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cache_creation=cache_creation,
        cache_hit=cache_hit,
        cache_creation_5m=cache.get("ephemeral_5m_input_tokens"),
        cache_creation_1h=cache.get("ephemeral_1h_input_tokens"),
        reasoning_tokens=output_details.get("thinking_tokens"),
        server_tool_usage={k: v for k, v in server.items() if isinstance(v, int)}
        or None,
        details={"inference_geo": geo} if geo else {},
    )


def _fields(value: Any) -> dict[str, Any]:
    """Read a provider block without keeping SDK objects in the response."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, dict):
        return value
    return (
        {k: v for k, v in vars(value).items() if not k.startswith("_")}
        if hasattr(value, "__dict__")
        else {}
    )


def _string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _signature(items: list[ResponseItem]) -> str | None:
    """Keep signed boundaries without duplicating plaintext in the signature."""
    blocks = [item for item in items if isinstance(item, ReasoningOutput)]
    if not blocks:
        return None
    if len(blocks) == 1 and not blocks[0].redacted and blocks[0].text:
        return blocks[0].signature
    parts = [
        {"redacted": b.encrypted_content}
        if b.redacted
        else {"length": len(b.text or ""), "signature": b.signature}
        for b in blocks
    ]
    return json.dumps({"provider": "anthropic", "items": parts})


def _thinking_blocks(msg: dict) -> list[dict]:
    """Replay only Anthropic thinking blocks, never arbitrary stored JSON."""
    signature = msg.get("reasoning_signature")
    text = msg.get("reasoning_content") or ""
    if not isinstance(signature, str) or not signature:
        return []
    if not signature.startswith("{"):
        return (
            [{"type": "thinking", "thinking": text, "signature": signature}]
            if text
            else []
        )
    try:
        payload = json.loads(signature)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict) or payload.get("provider") != "anthropic":
        return []
    parts = payload.get("items")
    if not isinstance(parts, list):
        return []
    blocks = []
    offset = 0
    for part in parts:
        if not isinstance(part, dict):
            return []
        if isinstance(part.get("redacted"), str):
            blocks.append({"type": "redacted_thinking", "data": part["redacted"]})
            continue
        length = part.get("length")
        if not isinstance(length, int) or length < 0:
            return []
        if sig := _string(part.get("signature")):
            blocks.append(
                {
                    "type": "thinking",
                    "thinking": text[offset : offset + length],
                    "signature": sig,
                }
            )
        offset += length
    # The gateway may strip reasoning_content before sending a message.
    return blocks if offset == len(text) else []


def _citation(value: Any) -> Citation:
    # Anthropic char/page indices refer to the *source*, not output text.
    data = _fields(value)
    return Citation(
        type=data.get("type", "unknown"),
        title=data.get("title") or data.get("document_title"),
        url=data.get("url"),
        text=data.get("cited_text"),
        document_index=data.get("document_index"),
        metadata=data,
    )


def _output_item(block: Any) -> ResponseItem:
    data = _fields(block)
    kind = data.get("type") or "unknown"
    if kind == "text":
        return TextOutput(
            text=data["text"],
            citations=[_citation(c) for c in data.get("citations") or []] or None,
        )
    if kind == "thinking":
        return ReasoningOutput(
            text=data.get("thinking"), signature=data.get("signature")
        )
    if kind == "redacted_thinking":
        return ReasoningOutput(redacted=True, encrypted_content=data["data"])
    if kind == "tool_use":
        return ToolCallOutput(
            tool_call=ToolCall(
                id=data["id"],
                function=Function(
                    name=data["name"],
                    arguments=json.dumps(data["input"], ensure_ascii=False),
                ),
            )
        )
    if kind == "server_tool_use":
        return ServerToolCallOutput(
            call_id=data["id"], name=data["name"], arguments=data.get("input")
        )
    if kind.endswith("_tool_result") and data.get("tool_use_id"):
        return ServerToolResultOutput(
            call_id=data["tool_use_id"],
            name=kind.removesuffix("_tool_result"),
            result=data.get("content"),
        )
    if kind == "container_upload":
        return FileOutput(file_id=data["file_id"])
    if kind == "refusal":
        return RefusalOutput(text=data.get("text") or data.get("refusal") or "")
    return UnknownOutput(original_type=kind, data=data)


def _response(
    message: Any,
    preset: ModelPreset,
    *,
    stream: bool,
    request_id: str | None = None,
    legacy: bool = False,
) -> UniResponse:
    """Normalize the SDK final snapshot identically for all request paths."""
    items = [_output_item(block) for block in message.content]
    usage = getattr(message, "usage", None)
    raw = _string(getattr(message, "stop_reason", None))
    reason = "context_length" if raw == "model_context_window_exceeded" else raw
    if reason is not None and reason not in get_args(STOP_REASON):
        reason = "other"
    incomplete = reason in {"context_length", "max_tokens", "pause_turn"}
    details = _fields(getattr(message, "stop_details", None))
    text = "".join(item.text for item in items if isinstance(item, TextOutput))
    refusal = (
        details.get("explanation") or text or None if reason == "refusal" else None
    )
    response = UniResponse(
        content=text if not legacy else text or None,
        tool_calls=None,
        output_items=items,
        reasoning_signature=_signature(items),
        refusal=refusal,
        safety=ResponseSafety(
            blocked=True, block_reason=details.get("category"), details=details
        )
        if reason == "refusal"
        else None,
        metadata=RequestMetadata(
            original_request_id=request_id
            or _string(getattr(message, "_request_id", None)),
            response_id=_string(getattr(message, "id", None)),
            requested_model=preset.model,
            model=getattr(message, "model", preset.model),
            adapter="anthropic",
            provider=preset.provider
            or (
                "anthropic"
                if not preset.base_url
                or urlsplit(preset.base_url).hostname == "api.anthropic.com"
                else None
            ),
            preset_name=preset.name,
            service_tier=_string(getattr(usage, "service_tier", None)),
            provider_metadata={"container": _fields(message.container)}
            if _string(getattr(getattr(message, "container", None), "id", None))
            else {},
            stop_sequence=_string(getattr(message, "stop_sequence", None)),
            stop_reason=cast(STOP_REASON | None, reason),
            raw_stop_reason=raw,
            status="incomplete" if incomplete else "completed",
            incomplete_details={"reason": raw} if incomplete else None,
        ),
        usage=_anthropic_usage(usage) if usage is not None else None,
    )
    return enrich(response, message, stream=stream)


class AnthropicFunctionSchema(BaseModel):
    """Validate Anthropic function definition structure"""

    name: str = Field(..., description="Function name")
    description: str = Field(..., description="Function description")
    input_schema: FunctionParametersSchema = Field(
        ..., description="Function parameter definition"
    )
    strict: bool = Field(
        False, description="Whether this is a strict function (strict match)"
    )


try:
    import anthropic
    from anthropic.types import (
        MessageParam,
        ToolChoiceParam,
        ToolUnionParam,
    )

    class AnthropicAdapter(ModelAdapter):
        """Anthropic Protocol Adapter"""

        @staticmethod
        def _split_inline_image(url: str) -> tuple[str, str] | None:
            """Split an inline ``data:`` URI into ``(media_type, base64_data)``.

            Returns ``None`` when ``url`` is not a data URI so the caller can
            fall back to the external-URL source. A data URI that cannot be
            expressed as an Anthropic ``base64`` source raises instead of being
            dropped: the provider needs both a media type and a base64 payload,
            and silently discarding the image would leave the model answering
            about a picture it never received.
            """
            if not url.startswith("data:"):
                return None
            header, _, payload = url.partition(",")
            meta = [part.strip() for part in header[len("data:") :].split(";")]
            media_type = meta[0] if meta else ""
            if not media_type:
                raise ValueError(
                    "Inline image data URI is missing its media type, expected "
                    "the form `data:image/png;base64,<payload>`"
                )
            if not any(part.lower() == "base64" for part in meta[1:]):
                raise ValueError(
                    "Inline image data URI must be base64-encoded; the "
                    "provider does not accept URL-encoded payloads"
                )
            if not payload:
                raise ValueError("Inline image data URI carries no payload")
            return media_type, payload

        @staticmethod
        def _convert_content_to_blocks(
            content: str | list[dict] | None,
        ) -> list[dict]:
            """Convert internal content to Anthropic content blocks.

            Images arrive in the OpenAI shape (``image_url`` with a ``url``) and
            are translated to the Anthropic ``image`` block. The provider takes
            three source variants and the URL decides which one applies: an
            inline ``data:`` URI becomes a ``base64`` source, anything else is
            passed through as a ``url`` source. A data URI sent as a ``url``
            source is rejected by the provider, so the split is not optional.
            """
            if content is None:
                return []
            if isinstance(content, str):
                # Plain text -> single text block
                return [{"type": "text", "text": content}]
            # Content is a list (may contain TextContent, ImageContent, etc.)
            blocks = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                item_type = item.get("type")
                if item_type == "text":
                    blocks.append({"type": "text", "text": item.get("text", "")})
                elif item_type == "image_url":
                    raw_source = item.get("image_url") or {}
                    image_url = (
                        raw_source.get("url", "")
                        if isinstance(raw_source, dict)
                        else str(raw_source)
                    )
                    if inline := AnthropicAdapter._split_inline_image(image_url):
                        media_type, data = inline
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "base64",
                                    "media_type": media_type,
                                    "data": data,
                                },
                            }
                        )
                    else:
                        blocks.append(
                            {
                                "type": "image",
                                "source": {
                                    "type": "url",
                                    "url": image_url,
                                },
                            }
                        )
                elif item_type == "file":
                    # ``file`` blocks need a beta header the adapter cannot inject, so they become a text note.
                    raw_file = item.get("file")
                    file_name = (
                        str(raw_file.get("filename") or raw_file.get("file_id") or "")
                        if isinstance(raw_file, dict)
                        else ""
                    )
                    blocks.append(
                        {
                            "type": "text",
                            "text": f"<file:{file_name} omitted: this adapter cannot carry file blocks>",
                        }
                    )
            return blocks or [{"type": "text", "text": ""}]

        @staticmethod
        def _convert_messages(internal_msgs: list[dict]) -> list[MessageParam]:
            """
            Convert internal (OpenAI-like) message format to Anthropic message list.

            Core rules:
            - system messages are kept directly (Anthropic supports role: "system")
            - user message content is converted to a content block array
            - assistant messages: if tool_calls are present, build tool_use blocks;
            otherwise convert to text blocks
            - tool messages: not emitted independently; merged with the preceding
            assistant message into a single user message containing tool_result blocks
            """
            converted = []
            temp_tool_results = []

            def flush_tool_results():
                """Pack collected tool results into a single user message"""
                nonlocal temp_tool_results
                if temp_tool_results:
                    converted.append({"role": "user", "content": temp_tool_results})
                    temp_tool_results = []

            for msg in internal_msgs:
                role = msg.get("role")
                content = msg.get("content")

                if role == "system":
                    flush_tool_results()
                    # System takes text only, so blocks are flattened here; non-text blocks get the gateway note.
                    if isinstance(content, list):
                        system_parts: list[str] = []
                        for item in content:
                            if not isinstance(item, dict):
                                if isinstance(item, str):
                                    system_parts.append(item)
                            elif item.get("type") == "text":
                                system_parts.append(str(item.get("text") or ""))
                            else:
                                system_parts.append(
                                    degraded_block_note(
                                        block_label_of_type(str(item.get("type")))
                                    )
                                )
                        text = "".join(system_parts)
                    else:
                        text = content or ""
                    converted.append({"role": "system", "content": text})

                elif role == "user":
                    flush_tool_results()
                    blocks = AnthropicAdapter._convert_content_to_blocks(content)
                    converted.append({"role": "user", "content": blocks})

                elif role == "assistant":
                    flush_tool_results()
                    tool_calls = msg.get("tool_calls")
                    blocks = _thinking_blocks(msg)
                    # Keep text produced alongside the call; dropping it loses context.
                    if content:
                        blocks.extend(
                            AnthropicAdapter._convert_content_to_blocks(content)
                        )
                    if tool_calls:
                        for raw_tc in tool_calls:
                            # raw_tc may be a dict or ToolCall object
                            tc = (
                                raw_tc
                                if isinstance(raw_tc, dict)
                                else raw_tc.model_dump()
                            )
                            func = tc.get("function", {})
                            blocks.append(
                                {
                                    "type": "tool_use",
                                    "id": tc.get("id", ""),
                                    "name": func.get("name", ""),
                                    "input": json.loads(func.get("arguments", "{}")),
                                }
                            )
                    # A reasoning-only turn with no replayable signature must
                    # not produce an invalid assistant message with content=[].
                    if blocks:
                        converted.append({"role": "assistant", "content": blocks})

                elif role == "tool":
                    tc_id = msg.get("tool_call_id", "")
                    # Keep tool_result blocks as-is: flattening would drop the image entirely.
                    temp_tool_results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": tc_id,
                            "content": (
                                AnthropicAdapter._convert_content_to_blocks(content)
                                if isinstance(content, list)
                                else (content or "")
                            ),
                        }
                    )
            flush_tool_results()
            return converted

        @staticmethod
        def _convert_tools(
            internal_tools: list[ToolFunctionSchema],
        ) -> list[ToolUnionParam]:
            """Convert internal ToolFunctionSchema list to Anthropic tool definitions"""
            anthropic_tools = []
            for tool in internal_tools:
                func = tool.function
                anthropic_tool = {
                    "name": func.name,
                    "description": func.description,
                    "input_schema": func.parameters.model_dump(exclude_none=True),
                    "strict": tool.strict,
                }
                anthropic_tools.append(anthropic_tool)
            return anthropic_tools

        @staticmethod
        def _convert_tool_choice(choice: ToolChoice | None) -> ToolChoiceParam:
            """Convert internal ToolChoice to Anthropic tool_choice parameter"""
            if choice is None or choice == "auto":
                return {"type": "auto"}
            if choice == "none":
                return {"type": "none"}
            if choice == "required":
                return {"type": "any"}
            if isinstance(choice, ToolFunctionSchema):
                return {
                    "type": "tool",
                    "name": choice.function.name,
                }
            raise ValueError(f"Invalid choice: {choice}")

        @override
        @normalize_adapter_errors("anthropic")
        @collect_response
        async def call_api(
            self, messages: Iterable, **kwargs
        ) -> AsyncGenerator[COMPLETION_RETURNING, None]:
            """Plain text generation (no tool calls)"""
            async with aclosing(self._generate(messages, None, None, kwargs)) as source:
                async for chunk in source:
                    yield cast(COMPLETION_RETURNING, chunk)

        @override
        @normalize_adapter_errors("anthropic")
        @collect_response
        async def agentic_call_api(
            self,
            messages: Iterable,
            tools: list[ToolFunctionSchema] | None = None,
            tool_choice: ToolChoice | None = None,
            **kwargs,
        ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
            """Generate text, thinking and tools in one request."""
            async with aclosing(
                self._generate(messages, tools, tool_choice, kwargs)
            ) as source:
                async for chunk in source:
                    yield chunk

        def _request(
            self,
            messages: Iterable,
            tools: list[ToolFunctionSchema] | None,
            tool_choice: ToolChoice | None,
            kwargs: dict[str, Any],
        ) -> tuple[anthropic.AsyncAnthropic, dict[str, Any]]:
            preset: ModelPreset = self.preset
            preset_config: ModelConfig = preset.config
            config: AmritaConfig = self.config
            if (
                preset.thinking_config
                and preset.thinking_config.thinking_type is not None
            ):
                # Send the type explicitly: some providers default thinking on.
                thinking: dict[str, object] = {
                    "type": preset.thinking_config.thinking_type
                }
                if preset.thinking_config.thinking_type == "enabled":
                    thinking["budget_tokens"] = int(
                        resolve_max_output(preset, config) / 2
                    )
                kwargs["thinking"] = thinking
            client = anthropic.AsyncAnthropic(
                api_key=preset.api_key,
                base_url=preset.base_url,
                timeout=config.llm.llm_timeout,
                max_retries=config.llm.max_retries,
            )

            internal_msgs = list(messages)
            anthropic_msgs: list[MessageParam] = self._convert_messages(internal_msgs)
            request_kwargs: dict = {
                "model": preset.model,
                "messages": anthropic_msgs,
                "max_tokens": resolve_max_output(preset, config),
                "top_p": preset_config.top_p,
                "temperature": preset_config.temperature,
            }
            if tools:
                request_kwargs["tools"] = self._convert_tools(tools)
                request_kwargs["tool_choice"] = self._convert_tool_choice(tool_choice)
            request_kwargs.update(kwargs)
            return client, request_kwargs

        async def _generate(
            self,
            messages: Iterable,
            tools: list[ToolFunctionSchema] | None,
            tool_choice: ToolChoice | None,
            kwargs: dict[str, Any],
        ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
            client, request = self._request(messages, tools, tool_choice, kwargs)
            if self.preset.config.stream:
                async with client.messages.stream(**request) as stream:
                    async for event in stream:
                        observe(event)
                        if event.type == "content_block_start":
                            block = event.content_block
                            if block.type in {
                                "tool_use",
                                "server_tool_use",
                            } and getattr(block, "name", None):
                                mark_output()
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            if delta.type == "thinking_delta" and delta.thinking:
                                mark_output()
                                yield MessageWithMetadata(
                                    content=delta.thinking,
                                    metadata=MessageMetadataPayload(
                                        type="reasoning_chunk",
                                        extra_type="thinking_delta",
                                    ),
                                )
                            elif delta.type == "text_delta":
                                if delta.text:
                                    mark_output()
                                yield delta.text
                            elif (
                                delta.type == "input_json_delta" and delta.partial_json
                            ):
                                mark_output()
                    # SDK assembles every block by index, including partial JSON,
                    # citations, and individual signatures, in provider order.
                    message = await stream.get_final_message()
                    result = _response(
                        message,
                        self.preset,
                        stream=True,
                        request_id=getattr(stream, "request_id", None),
                    )
            else:
                message = await client.messages.create(**request)
                result = _response(message, self.preset, stream=False)
                for item in result.output_items or []:
                    if isinstance(item, ReasoningOutput) and item.text:
                        yield MessageWithMetadata(
                            content=item.text,
                            metadata=MessageMetadataPayload(
                                type="reasoning_chunk", extra_type="thinking"
                            ),
                        )
                if result.content or not result.tool_calls:
                    yield result.content
            yield result

        @override
        @normalize_adapter_errors("anthropic")
        @collect_response
        async def call_tools(
            self,
            messages: Iterable,
            tools: list[ToolFunctionSchema],
            tool_choice: ToolChoice | None = None,
            **kwargs,
        ) -> UniResponse[str | None, list[ToolCall] | None]:
            """Tool call specific interface; returns tool_calls in UniResponse"""
            client, request = self._request(
                model_dump(messages), tools, tool_choice, kwargs
            )
            message = await client.messages.create(**request)
            return _response(message, self.preset, stream=False, legacy=True)

        features = FeatureFlag(
            agentic_call=True,
            input_multimodal=True,
            tool_result_multimodal=True,  # tool_result carries content blocks natively.
            fetch_models=True,
            output_modalities=frozenset({"text", "file"}),
        )

        @classmethod
        @normalize_adapter_errors("anthropic")
        async def fetch_models(cls, preset: ModelPreset) -> list[ModelInfo]:
            """List the models the endpoint advertises on ``/v1/models``."""
            client = anthropic.AsyncAnthropic(
                api_key=preset.api_key,
                base_url=preset.base_url,
            )
            page = await client.models.list()
            return [
                ModelInfo.model_validate(
                    {
                        "id": item.id,
                        "name": getattr(item, "display_name", None),
                        "created_at": getattr(item, "created_at", None),
                    }
                )
                for item in page.data
            ]

        @staticmethod
        def get_adapter_protocol() -> tuple[str, str]:
            return ("anthropic", "claude")

    __all__ = ["AnthropicAdapter", "AnthropicFunctionSchema"]
except ModuleNotFoundError as exc:
    # Schema is SDK-free; don't re-raise.
    if exc.name == "anthropic":
        logger.info(
            "Anthropic SDK not found, this isn't a bug or crash. Install it by `amrita-core[anthropic]` then AnthropicAdapter will be available."
        )
    else:
        logger.warning(
            f"Anthropic SDK is installed but failed to import because `{exc}`, so AnthropicAdapter will not be available."
        )
    __all__ = ["AnthropicFunctionSchema"]
