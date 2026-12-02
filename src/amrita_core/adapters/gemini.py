from __future__ import annotations

import base64
import json
from collections.abc import AsyncGenerator, Iterable, Sequence
from typing import Any

from typing_extensions import override

from amrita_core.base.adapter import (
    AGENTIC_RETURNING,
    COMPLETION_RETURNING,
    FeatureFlag,
    ModelAdapter,
)
from amrita_core.contents import MessageMetadataPayload, MessageWithMetadata
from amrita_core.exceptions import normalize_adapter_errors
from amrita_core.tools.models import ToolChoice, ToolFunctionSchema
from amrita_core.types import (
    EmbeddingChunk,
    Function,
    ModelInfo,
    ModelPreset,
    ToolCall,
    UniResponse,
    UniResponseUsage,
)
from amrita_core.types.preset import resolve_max_output
from amrita_core.types.response import STOP_REASON, RequestMetadata
from amrita_core.utils import model_dump

_FINISH_REASONS: dict[str, STOP_REASON] = {
    "STOP": "stop_sequence",
    "MAX_TOKENS": "max_tokens",
    "SAFETY": "refusal",
    "RECITATION": "refusal",
    "LANGUAGE": "refusal",
    "BLOCKLIST": "refusal",
    "PROHIBITED_CONTENT": "refusal",
    "SPII": "refusal",
    "IMAGE_SAFETY": "refusal",
    "IMAGE_PROHIBITED_CONTENT": "refusal",
}


def _field(value: object, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


def _usage(response: object) -> UniResponseUsage[int] | None:
    usage = _field(response, "usage_metadata")
    if usage is None:
        return None
    prompt = _field(usage, "prompt_token_count") or 0
    completion = _field(usage, "candidates_token_count") or 0
    # Gemini's candidate count may omit thought tokens. The provider's total is
    # authoritative rather than reconstructing it from an incomplete subset.
    return UniResponseUsage[int](
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=_field(usage, "total_token_count") or prompt + completion,
        cache_hit=_field(usage, "cached_content_token_count"),
    )


def _metadata(response: object, model: str) -> RequestMetadata:
    finish = None
    candidates = _field(response, "candidates") or []
    if candidates:
        reason = _field(candidates[0], "finish_reason")
        finish = _FINISH_REASONS.get(str(getattr(reason, "value", reason)))
    return RequestMetadata(
        original_request_id=_field(response, "response_id"),
        model=_field(response, "model_version") or model,
        stop_reason=finish,
    )


def _inline_part(url: str, default_mime: str | None = None) -> dict | None:
    if not url.startswith("data:"):
        return None
    header, separator, data = url.partition(",")
    if not separator or not data:
        raise ValueError("Inline Gemini data URI must contain a payload")
    media_type = header[5:].split(";", 1)[0] or default_mime
    if not media_type:
        raise ValueError("Inline Gemini data URI must declare a MIME type")
    try:
        decoded = base64.b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError("Inline Gemini data must be base64 encoded") from exc
    return {"inline_data": {"mime_type": media_type, "data": decoded}}


def _parts(content: object) -> list[dict]:
    if content is None:
        return []
    if isinstance(content, str):
        return [{"text": content}]
    if not isinstance(content, Sequence):
        return [{"text": str(content)}]
    parts = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text":
            parts.append({"text": str(item.get("text") or "")})
        elif kind == "image_url":
            image = item.get("image_url") or {}
            url = _field(image, "url") or ""
            if inline := _inline_part(url, "image/png"):
                parts.append(inline)
            else:
                parts.append({"file_data": {"file_uri": url}})
        elif kind == "file":
            file = item.get("file") or {}
            mime = _field(file, "type")
            if uri := _field(file, "file_id"):
                parts.append({"file_data": {"file_uri": uri, "mime_type": mime}})
            else:
                data = _field(file, "file_data") or ""
                if not data.startswith("data:"):
                    data = f"data:{mime};base64,{data}"
                if inline := _inline_part(data, mime):
                    parts.append(inline)
    return parts


class GeminiAdapter(ModelAdapter):
    """Gemini Developer API adapter using the native Google Gen AI protocol."""

    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=True,
        fetch_models=True,
    )

    @staticmethod
    def _convert_messages(
        messages: Iterable,
    ) -> tuple[list[dict], list[str]]:
        contents: list[dict] = []
        system: list[str] = []
        tool_results: list[dict] = []

        def flush_tools() -> None:
            if tool_results:
                contents.append({"role": "user", "parts": tool_results.copy()})
                tool_results.clear()

        for msg in model_dump(messages):
            role = msg.get("role")
            content = msg.get("content")
            if role == "system":
                flush_tools()
                system.extend(
                    part["text"] for part in _parts(content) if "text" in part
                )
            elif role == "user":
                flush_tools()
                contents.append({"role": "user", "parts": _parts(content)})
            elif role == "assistant":
                flush_tools()
                parts: list[Any] = _parts(content)
                for call in msg.get("tool_calls") or []:
                    function = call.get("function", {})
                    try:
                        arguments = json.loads(function.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        arguments = {}
                    part: dict[str, Any] = {
                        "function_call": {
                            "id": call.get("id"),
                            "name": function.get("name"),
                            "args": arguments,
                        }
                    }
                    # Thought signatures authenticate model/tool turns. They
                    # are bytes in the SDK and base64 strings in our message model.
                    if signature := msg.get("reasoning_signature"):
                        part["thought_signature"] = base64.b64decode(signature)
                    parts.append(part)
                if not msg.get("tool_calls") and (
                    signature := msg.get("reasoning_signature")
                ):
                    if parts:
                        parts[-1]["thought_signature"] = base64.b64decode(signature)
                contents.append({"role": "model", "parts": parts})
            elif role == "tool":
                parts = _parts(content)
                text = "".join(part.get("text", "") for part in parts)
                media = [
                    {
                        "inline_data" if "inline_data" in part else "file_data": part[
                            "inline_data" if "inline_data" in part else "file_data"
                        ]
                    }
                    for part in parts
                    if "inline_data" in part or "file_data" in part
                ]
                response: dict[str, Any] = {"output": text}
                response_part = {
                    "function_response": {
                        "id": msg.get("tool_call_id"),
                        "name": msg.get("name") or "tool",
                        "response": response,
                    }
                }
                if media:
                    response_part["function_response"]["parts"] = media
                tool_results.append(response_part)
        flush_tools()
        return contents, system

    @staticmethod
    def _tool_config(
        tools: list[ToolFunctionSchema] | None, choice: ToolChoice | None
    ) -> dict:
        result: dict[str, Any] = {}
        if tools:
            result["tools"] = [
                {
                    "function_declarations": [
                        {
                            "name": tool.function.name,
                            "description": tool.function.description,
                            "parameters_json_schema": tool.function.parameters.model_dump(
                                exclude_none=True
                            ),
                        }
                        for tool in tools
                    ]
                }
            ]
            mode = "AUTO"
            allowed: list[str] | None = None
            if choice == "none":
                mode = "NONE"
            elif choice == "required":
                mode = "ANY"
            elif isinstance(choice, ToolFunctionSchema):
                mode = "ANY"
                allowed = [choice.function.name]
            elif choice is not None and choice != "auto":
                raise ValueError(f"Invalid tool choice: {choice}")
            result["tool_config"] = {
                "function_calling_config": {
                    "mode": mode,
                    "allowed_function_names": allowed,
                }
            }
        return result

    def _generation_config(
        self, stop: str | list[str] | None = None, **kwargs: Any
    ) -> dict:
        preset = self.preset
        model_config = preset.config
        thinking_config = preset.thinking_config
        thinking: dict[str, Any] = {}
        if thinking_config is not None:
            if thinking_config.thinking_type is not None:
                thinking["include_thoughts"] = (
                    thinking_config.thinking_type == "enabled"
                )
                if thinking_config.thinking_type == "disabled":
                    thinking["thinking_budget"] = 0
            elif thinking_config.enable_thinking is not None:
                thinking["include_thoughts"] = thinking_config.enable_thinking
            if thinking_config.thinking_effort:
                effort = thinking_config.thinking_effort.lower()
                if preset.model.startswith("gemini-3") and effort in {
                    "minimal",
                    "low",
                    "medium",
                    "high",
                    "xhigh",
                }:
                    thinking["thinking_level"] = effort.upper()
        contents, system = self._convert_messages(kwargs.pop("messages"))
        config = {
            "system_instruction": system or None,
            "max_output_tokens": resolve_max_output(preset, self.config),
            "temperature": model_config.temperature,
            "top_p": model_config.top_p,
            "top_k": model_config.top_k,
            "automatic_function_calling": {"disable": True},
            "thinking_config": thinking or None,
            "stop_sequences": [stop] if isinstance(stop, str) else stop,
            **kwargs.pop("generation_config", {}),
            **kwargs,
        }
        return {"contents": contents, "config": config}

    def _client(self):
        from google.genai import Client, types

        return Client(
            api_key=self.preset.api_key or None,
            http_options=types.HttpOptions(
                base_url=self.preset.base_url or None,
                # Google uses milliseconds, unlike the OpenAI/Anthropic clients.
                timeout=self.config.llm.llm_timeout * 1000,
                retry_options=types.HttpRetryOptions(
                    attempts=self.config.llm.max_retries + 1
                ),
            ),
        ).aio

    async def _generate(
        self,
        messages: Iterable,
        tools: list[ToolFunctionSchema] | None = None,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
        request = self._generation_config(messages=messages, **kwargs)
        request["config"].update(self._tool_config(tools, tool_choice))
        client = self._client()
        text = ""
        reasoning = ""
        signature = ""
        calls: list[ToolCall] = []
        response = None
        response_id: str | None = None
        try:
            if self.preset.config.stream:
                stream = await client.models.generate_content_stream(
                    model=self.preset.model, **request
                )
                async for chunk in stream:
                    response = chunk
                    response_id = chunk.response_id or response_id
                    for part in chunk.parts or []:
                        if part.thought_signature:
                            signature = part.thought_signature
                        if part.text is not None:
                            if part.thought:
                                reasoning += part.text
                                yield MessageWithMetadata(
                                    content=part.text,
                                    metadata=MessageMetadataPayload(
                                        type="reasoning_chunk",
                                        extra_type="thinking_delta",
                                    ),
                                )
                            else:
                                text += part.text
                                yield part.text
                        if part.function_call and part.function_call.name:
                            calls.append(
                                self._tool_call(part.function_call, len(calls))
                            )
            else:
                response = await client.models.generate_content(
                    model=self.preset.model, **request
                )
                for part in response.parts or []:
                    if part.thought_signature:
                        signature = part.thought_signature
                    if part.text is not None:
                        if part.thought:
                            reasoning += part.text
                            yield MessageWithMetadata(
                                content=part.text,
                                metadata=MessageMetadataPayload(
                                    type="reasoning_chunk", extra_type="thinking"
                                ),
                            )
                        else:
                            text += part.text
                            yield part.text
                    if part.function_call and part.function_call.name:
                        calls.append(self._tool_call(part.function_call, len(calls)))
            metadata = (
                _metadata(response, self.preset.model)
                if response is not None
                else RequestMetadata(model=self.preset.model)
            )
            metadata.original_request_id = response_id or metadata.original_request_id
            yield UniResponse(
                content=text,
                tool_calls=calls or None,
                reasoning_content=reasoning or None,
                reasoning_signature=(
                    base64.b64encode(signature).decode("ascii") if signature else None
                ),
                usage=_usage(response) if response is not None else None,
                metadata=metadata,
            )
        finally:
            await client.aclose()

    @staticmethod
    def _tool_call(call: object, index: int) -> ToolCall:
        return ToolCall(
            id=_field(call, "id") or f"gemini-call-{index}",
            function=Function(
                name=_field(call, "name"),
                arguments=json.dumps(_field(call, "args") or {}, ensure_ascii=False),
            ),
        )

    @override
    @normalize_adapter_errors("gemini")
    async def call_api(
        self, messages: Iterable, **kwargs: Any
    ) -> AsyncGenerator[COMPLETION_RETURNING, None]:
        async for item in self._generate(messages, **kwargs):
            yield item  # type: ignore[misc]

    @override
    @normalize_adapter_errors("gemini")
    async def agentic_call_api(
        self,
        messages: Iterable,
        tools: list[ToolFunctionSchema] | None = None,
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
        async for item in self._generate(messages, tools, tool_choice, **kwargs):
            yield item

    @override
    @normalize_adapter_errors("gemini")
    async def call_tools(
        self,
        messages: Iterable,
        tools: list[ToolFunctionSchema],
        tool_choice: ToolChoice | None = None,
        **kwargs: Any,
    ) -> UniResponse[str | None, list[ToolCall] | None]:
        response = None
        async for item in self._generate(messages, tools, tool_choice, **kwargs):
            if isinstance(item, UniResponse):
                response = item
        assert response is not None
        return response  # type: ignore[return-value]

    @override
    @normalize_adapter_errors("gemini")
    async def call_embed(
        self, texts: Sequence[str], **kwargs: Any
    ) -> Sequence[EmbeddingChunk]:
        if isinstance(texts, str):
            raise ValueError(
                "Texts cannot be string, please pass a sequence of strings"
            )
        client = self._client()
        try:
            response = await client.models.embed_content(
                model=self.preset.model,
                contents=list(texts),
                config=kwargs or None,  # type: ignore[arg-type]
            )
            return [
                EmbeddingChunk(embedding=embedding.values or [], index=index)
                for index, embedding in enumerate(response.embeddings or [])
            ]
        finally:
            await client.aclose()

    @classmethod
    @normalize_adapter_errors("gemini")
    async def fetch_models(cls, preset: ModelPreset) -> list[ModelInfo]:
        from google.genai import Client, types

        # Reuse the global configuration when initialized, while remaining
        # usable as a class-level discovery API without an application runtime.
        try:
            adapter = cls(preset=preset)
            client = adapter._client()
        except RuntimeError:
            client = Client(
                api_key=preset.api_key or None,
                http_options=types.HttpOptions(base_url=preset.base_url or None),
            ).aio
        try:
            return [
                ModelInfo(
                    id=model.name or "",
                    name=model.display_name,
                    context_window=model.input_token_limit,
                    max_output_tokens=model.output_token_limit,
                )
                async for model in await client.models.list()
            ]
        finally:
            await client.aclose()

    @staticmethod
    def get_adapter_protocol() -> str:
        return "gemini"


__all__ = ["GeminiAdapter"]
