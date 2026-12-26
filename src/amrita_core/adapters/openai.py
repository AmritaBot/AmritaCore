from collections.abc import AsyncGenerator, Iterable, Sequence
from contextlib import aclosing
from datetime import datetime, timezone
from typing import Any, cast

import openai
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_message_param import ChatCompletionMessageParam
from openai.types.chat.chat_completion_named_tool_choice_param import (
    ChatCompletionNamedToolChoiceParam,
)
from openai.types.chat.chat_completion_named_tool_choice_param import (
    Function as OPENAI_Function,
)
from openai.types.chat.chat_completion_tool_choice_option_param import (
    ChatCompletionToolChoiceOptionParam,
)
from openai.types.chat.chat_completion_tool_param import ChatCompletionToolParam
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
from amrita_core.exceptions import AdapterRequestError, normalize_adapter_errors
from amrita_core.metrics import mark_output
from amrita_core.tools.models import (
    ToolChoice,
    ToolFunctionSchema,
)
from amrita_core.types import (
    EmbeddingChunk,
    ModelConfig,
    ModelInfo,
    ModelPreset,
    ToolCall,
    UniResponse,
    UniResponseUsage,
)
from amrita_core.types.preset import resolve_max_output
from amrita_core.types.response import STOP_REASON, RequestMetadata, ResponseSafety
from amrita_core.utils import model_dump

R2R_MAP: dict[str, STOP_REASON] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "content_filter": "content_filter",
    "function_call": "tool_use",
    "insufficient_system_resource": "resource_exhausted",
    "model_context_window_exceeded": "context_length",
    "refusal": "refusal",
}


def _fields(value: Any) -> dict[str, Any]:
    """Read SDK objects and OpenAI-compatible extensions uniformly."""
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return vars(value) if hasattr(value, "__dict__") else {}


def _usage(raw: Any) -> UniResponseUsage:
    data = _fields(raw).copy()
    prompt = _fields(data.pop("prompt_tokens_details", None))
    output = _fields(data.pop("completion_tokens_details", None))
    inputs = data.pop("prompt_tokens", None)
    outputs = data.pop("completion_tokens", None)
    total = data.pop("total_tokens", None)
    if total is None and inputs is not None and outputs is not None:
        total = inputs + outputs
    usage = UniResponseUsage(
        prompt_tokens=inputs,
        completion_tokens=outputs,
        total_tokens=total,
        cache_hit=data.pop("prompt_cache_hit_tokens", prompt.get("cached_tokens")),
        cache_miss=data.pop("prompt_cache_miss_tokens", None),
        reasoning_tokens=output.get(
            "reasoning_tokens", data.pop("reasoning_tokens", None)
        ),
        audio_input_tokens=prompt.get("audio_tokens"),
        audio_output_tokens=output.get("audio_tokens"),
        image_input_tokens=prompt.get("image_tokens"),
        image_output_tokens=output.get("image_tokens"),
        accepted_prediction_tokens=output.get("accepted_prediction_tokens"),
        rejected_prediction_tokens=output.get("rejected_prediction_tokens"),
        details=data,
    )
    if prompt:
        usage.details["prompt_tokens_details"] = prompt
    if output:
        usage.details["completion_tokens_details"] = output
    return usage


def _image(part: dict) -> dict:
    source = part.get("image_url", part)
    url = source if isinstance(source, str) else _fields(source).get("url")
    data = part.get("data") or part.get("b64_json")
    mime = part.get("mime_type")
    if url and url.startswith("data:") and ";base64," in url:
        mime, data = url[5:].split(";base64,", 1)
        url = None
    if not (url or data or part.get("file_id")):
        return {"type": "unknown", "original_type": "image", "data": part}
    return {
        "type": "image",
        "url": url,
        "data": data,
        "mime_type": mime,
        "file_id": part.get("file_id"),
        "width": part.get("width"),
        "height": part.get("height"),
        "revised_prompt": part.get("revised_prompt"),
    }


class _ChatResponse:
    """Accumulate a single Chat Completions response in wire order."""

    def __init__(self, preset: ModelPreset, request_id: str | None) -> None:
        self.metadata = RequestMetadata(
            model=preset.model,
            requested_model=preset.model,
            original_request_id=request_id,
            adapter="openai",
            provider=preset.provider,
            preset_name=preset.name,
        )
        self.usage: UniResponseUsage | None = None
        self.reasoning_signature = ""
        self.items: list[dict] = []
        self.calls: dict[int, dict] = {}
        self.audio: dict | None = None
        self.logprobs: dict[str, list] = {}
        self.safety: ResponseSafety | None = None
        self.citations: list[dict] = []
        self.annotations: list[dict] = []

    def _annotate(self, raw: Any) -> None:
        annotation = _fields(raw)
        kind = annotation.get("type", "unknown")
        fields = _fields(annotation.get(kind, annotation))
        self.annotations.append(
            {
                "type": kind,
                "start_index": fields.get("start_index"),
                "end_index": fields.get("end_index"),
                "text": fields.get("text"),
                "metadata": fields,
            }
        )
        if kind in ("url_citation", "file_citation"):
            self.citations.append({**fields, "type": kind})

    def _text(self, kind: str, text: str, *, merge: bool) -> None:
        if merge and self.items and self.items[-1]["type"] == kind:
            self.items[-1]["text"] += text
        else:
            self.items.append({"type": kind, "text": text})

    def _tool(self, raw: Any, index: int) -> bool:
        call = _fields(raw)
        if call.get("type") not in (None, "function"):
            self.items.append(
                {"type": "unknown", "original_type": call["type"], "data": call}
            )
            return bool(call.get("custom"))
        fn = _fields(call.get("function"))
        if not (call.get("id") or fn.get("name") or fn.get("arguments")):
            return False
        idx = call["index"] if call.get("index") is not None else index
        if idx not in self.calls:
            self.calls[idx] = {
                "id": f"call_{idx}",
                "function": {"name": "", "arguments": ""},
            }
            self.items.append({"type": "tool_call", "tool_call": self.calls[idx]})
        slot = self.calls[idx]
        if call.get("id"):
            slot["id"] = call["id"]
        if fn.get("name"):
            slot["function"]["name"] = fn["name"]
        slot["function"]["arguments"] += fn.get("arguments") or ""
        return True

    def _message(
        self, message: Any, *, stream: bool
    ) -> list[str | MessageWithMetadata]:
        msg = _fields(message)
        chunks: list[str | MessageWithMetadata] = []
        generated = False
        # Some Claude gateways expose the native signature alongside the
        # reasoning text, including as a separate final delta. Never derive
        # a signature from text or count a signature-only delta as output.
        signature = msg.get("reasoning_signature")
        if isinstance(signature, str):
            self.reasoning_signature += signature
        if thinking := msg.get("reasoning_content") or msg.get("reasoning"):
            self._text("reasoning", str(thinking), merge=stream)
            chunks.append(
                MessageWithMetadata(
                    content=str(thinking),
                    metadata=MessageMetadataPayload(
                        type="reasoning_chunk", extra_type="cot_chunk"
                    ),
                )
            )
        content = msg.get("content")
        if isinstance(content, str) and content:
            self._text("text", content, merge=stream)
            chunks.append(content)
        elif isinstance(content, list):
            for raw in content:
                part = _fields(raw)
                kind = part.get("type", "unknown")
                if kind in ("text", "output_text"):
                    if text := part.get("text"):
                        self._text("text", text, merge=False)
                        chunks.append(text)
                elif kind in ("image", "image_url", "output_image"):
                    self.items.append(_image(part))
                    generated = True
                elif kind == "refusal":
                    self._text(
                        "refusal",
                        part.get("refusal") or part.get("text", ""),
                        merge=False,
                    )
                    generated = True
                else:
                    self.items.append(
                        {"type": "unknown", "original_type": kind, "data": part}
                    )
        if refusal := msg.get("refusal"):
            self._text("refusal", refusal, merge=stream)
            generated = True
        for image in msg.get("images") or []:
            self.items.append(_image(_fields(image)))
            generated = True
        if audio := _fields(msg.get("audio")):
            if self.audio is None:
                self.audio = {"type": "audio"}
                self.items.append(self.audio)
            for key in ("id", "expires_at", "mime_type", "url", "file_id"):
                if key in audio:
                    self.audio[key] = audio[key]
            for key in ("transcript", "data"):
                if value := audio.get(key):
                    self.audio[key] = self.audio.get(key, "") + value
                    generated = True
        for annotation in msg.get("annotations") or []:
            self._annotate(annotation)
        for index, call in enumerate(msg.get("tool_calls") or []):
            generated |= self._tool(call, index)
        if msg.get("function_call"):
            generated |= self._tool({"function": msg["function_call"]}, 0)
        if stream and (generated or chunks):
            mark_output()
        return chunks

    def consume(self, raw: Any, *, stream: bool) -> list[str | MessageWithMetadata]:
        meta = self.metadata
        meta.model = getattr(raw, "model", None) or meta.model
        meta.response_id = getattr(raw, "id", None) or meta.response_id
        meta.system_fingerprint = (
            getattr(raw, "system_fingerprint", None) or meta.system_fingerprint
        )
        meta.service_tier = getattr(raw, "service_tier", None) or meta.service_tier
        meta.provider = getattr(raw, "provider", None) or meta.provider
        meta.model_version = getattr(raw, "model_version", None) or meta.model_version
        if metadata := getattr(raw, "metadata", None):
            meta.provider_metadata.update(_fields(metadata))
        for url in getattr(raw, "citations", None) or []:
            if isinstance(url, str):
                self.citations.append({"type": "url_citation", "url": url})
        if (created := getattr(raw, "created", None)) is not None:
            meta.created_at = datetime.fromtimestamp(created, tz=timezone.utc)
        if getattr(raw, "usage", None) is not None:
            self.usage = _usage(raw.usage)
        if prompt_filters := getattr(raw, "prompt_filter_results", None):
            self.safety = self.safety or ResponseSafety()
            self.safety.prompt_feedback = {"prompt_filter_results": prompt_filters}
        if not raw.choices:
            return []
        choice = raw.choices[0]
        if reason := getattr(choice, "finish_reason", None):
            meta.raw_stop_reason = reason
            meta.stop_sequence = getattr(choice, "stop_sequence", None)
            meta.stop_reason = (
                "stop_sequence"
                if reason == "stop" and meta.stop_sequence
                else R2R_MAP.get(reason, "other")
            )
            meta.status = (
                "incomplete"
                if meta.stop_reason
                in (
                    "max_tokens",
                    "content_filter",
                    "context_length",
                    "resource_exhausted",
                )
                else "completed"
            )
        if filters := getattr(choice, "content_filter_results", None):
            self.safety = self.safety or ResponseSafety()
            self.safety.content_filter_results = _fields(filters)
        if meta.stop_reason == "content_filter":
            self.safety = self.safety or ResponseSafety()
            self.safety.blocked = True
            self.safety.block_reason = meta.raw_stop_reason
        probabilities = _fields(getattr(choice, "logprobs", None))
        for key in ("content", "refusal"):
            if probabilities.get(key):
                self.logprobs.setdefault(key, []).extend(probabilities[key])
        return self._message(
            getattr(choice, "delta", None) if stream else choice.message, stream=stream
        )

    def finish(self, raw: Any, *, stream: bool, legacy: bool = False) -> UniResponse:
        if self.audio and not any(
            self.audio.get(key) for key in ("id", "url", "file_id", "data")
        ):
            self.items[self.items.index(self.audio)] = {
                "type": "unknown",
                "original_type": "audio",
                "data": self.audio,
            }
        if self.metadata.stop_reason in (None, "end_turn") and any(
            item["type"] == "refusal" for item in self.items
        ):
            self.metadata.stop_reason = "refusal"
        content = "".join(i["text"] for i in self.items if i["type"] == "text")
        if self.reasoning_signature:
            blocks = [item for item in self.items if item["type"] == "reasoning"]
            if len(blocks) == 1:
                blocks[0]["signature"] = self.reasoning_signature
        response = UniResponse.model_validate(
            {
                "content": content or (None if legacy else ""),
                "reasoning_signature": self.reasoning_signature or None,
                "tool_calls": [self.calls[k] for k in sorted(self.calls)] or None,
                "output_items": self.items or None,
                "usage": self.usage,
                "metadata": self.metadata,
                "safety": self.safety,
                "logprobs": self.logprobs or None,
                "citations": self.citations or None,
                "annotations": self.annotations or None,
            }
        )
        return enrich(response, raw, stream=stream)


async def _responses(
    completion: Any, preset: ModelPreset, *, plain: bool
) -> AsyncGenerator[AGENTIC_RETURNING, None]:
    if isinstance(completion, openai.AsyncStream):
        async with completion as stream:
            headers = stream.response.headers
            request_id = (
                headers.get("x-request-id")
                or headers.get("x-ds-trace-id")
                or headers.get("eo-log-uuid")
                or getattr(stream, "_request_id", None)
            )
            chat = _ChatResponse(preset, request_id)
            last_chunk = None
            async for chunk in stream:
                observe(chunk)
                last_chunk = chunk
                for delta in chat.consume(chunk, stream=True):
                    yield delta
        yield chat.finish(last_chunk, stream=True)
    elif isinstance(completion, ChatCompletion):
        chat = _ChatResponse(preset, getattr(completion, "_request_id", None))
        for delta in chat.consume(completion, stream=False):
            yield delta
        result = chat.finish(completion, stream=False)
        if plain and not result.content:
            yield ""
        yield result
    else:
        raise RuntimeError("Received unexpected response type")


def _prepare_options(preset: ModelPreset, kwargs: dict) -> None:
    for opts in (kwargs, kwargs.get("extra_body") or {}):
        if opts.get("n") not in (None, 1):
            raise AdapterRequestError(
                "UniResponse supports only n=1", protocol="openai"
            )
    kwargs.setdefault("extra_body", {})
    if preset.thinking_config is not None:
        if preset.thinking_config.thinking_type is not None:
            kwargs["extra_body"].setdefault("thinking", {}).setdefault(
                "type", preset.thinking_config.thinking_type
            )
        if preset.thinking_config.enable_thinking:
            kwargs["extra_body"].setdefault("enable_thinking", True)

        if preset.thinking_config.thinking_effort:
            kwargs.update({"reasoning_effort": preset.thinking_config.thinking_effort})


def _convert_tools(tools: list[ToolFunctionSchema]) -> list[ChatCompletionToolParam]:
    """Serialize tool schemas into the Chat Completions shape explicitly.

    Handing the pydantic objects to the SDK is not enough: it serializes them
    with ``exclude_unset``, and ``type`` / ``strict`` carry defaults, so they are
    dropped and the provider rejects the request with "tools[0]: missing field
    `type`". ``strict`` also belongs inside ``function`` here — at the tool's top
    level the schema ignores it.
    """
    converted: list[dict] = []
    for tool in tools:
        function = tool.function.model_dump(exclude_none=True)
        function["strict"] = tool.strict
        converted.append({"type": "function", "function": function})
    return cast(list[ChatCompletionToolParam], converted)


class OpenAIAdapter(ModelAdapter):
    """OpenAI Chat Completions and compatible protocols."""

    __override__ = True
    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=False,  # tool messages carry text blocks only.
        fetch_models=True,
        output_modalities=frozenset({"text", "image", "audio"}),
    )

    @override
    @normalize_adapter_errors("openai")
    @collect_response
    async def call_api(
        self,
        messages: Iterable[ChatCompletionMessageParam],
        stop: str | list[str] | None = None,
        **kwargs,
    ) -> AsyncGenerator[COMPLETION_RETURNING, None]:
        """Call OpenAI API to get chat responses"""
        preset: ModelPreset = self.preset
        preset_config: ModelConfig = preset.config
        config: AmritaConfig = self.config
        messages = model_dump(messages)
        client = openai.AsyncOpenAI(
            base_url=preset.base_url,
            api_key=preset.api_key,
            timeout=config.llm.llm_timeout,
            max_retries=config.llm.max_retries,
        )
        _prepare_options(preset, kwargs)

        if stream := preset.config.stream:
            kwargs.update({"stream_options": {"include_usage": True}})
        if stop:
            kwargs["stop"] = stop
        completion = await client.chat.completions.create(
            model=preset.model,
            messages=messages,
            max_tokens=resolve_max_output(preset, config),
            top_p=preset_config.top_p,
            temperature=preset_config.temperature,
            stream=stream,
            **kwargs,
        )
        async with aclosing(_responses(completion, preset, plain=True)) as source:
            async for part in source:
                yield cast(COMPLETION_RETURNING, part)

    @override
    @normalize_adapter_errors("openai")
    @collect_response
    async def agentic_call_api(
        self,
        messages: Iterable,
        tools: list[ToolFunctionSchema] | None = None,
        tool_choice: ToolChoice | None = None,
        stop: str | list[str] | None = None,
        **kwargs,
    ) -> AsyncGenerator[AGENTIC_RETURNING, None]:
        """Stream text *and* tool calls from a single request.

        ``call_api`` streams text only and ``call_tools`` returns tool calls
        without streaming, so neither can drive an agent loop that has to show
        output while still accepting another tool round. Text deltas are yielded
        as they arrive and the trailing ``UniResponse`` carries the assembled
        ``tool_calls``; empty ``tool_calls`` means the model produced the final
        answer instead of another tool round.
        """
        preset: ModelPreset = self.preset
        preset_config: ModelConfig = preset.config
        config: AmritaConfig = self.config
        messages = model_dump(messages)

        if not tool_choice:
            choice: ChatCompletionToolChoiceOptionParam = "auto"
        elif isinstance(tool_choice, ToolFunctionSchema):
            choice = ChatCompletionNamedToolChoiceParam(
                function=OPENAI_Function(name=tool_choice.function.name),
                type=tool_choice.type,
            )
        else:
            choice = tool_choice

        client = openai.AsyncOpenAI(
            base_url=preset.base_url,
            api_key=preset.api_key,
            timeout=config.llm.llm_timeout,
            max_retries=config.llm.max_retries,
        )

        _prepare_options(preset, kwargs)

        stream = bool(preset_config.stream)
        if stream:
            kwargs.update({"stream_options": {"include_usage": True}})

        request_kwargs: dict = {
            "model": preset.model,
            "messages": messages,
            "max_tokens": resolve_max_output(preset, config),
            "top_p": preset_config.top_p,
            "temperature": preset_config.temperature,
            "stream": stream,
        }
        if stop:
            request_kwargs["stop"] = stop
        if tools:
            request_kwargs["tools"] = _convert_tools(tools)
            request_kwargs["tool_choice"] = choice
        request_kwargs.update(kwargs)

        completion = await client.chat.completions.create(**request_kwargs)

        async with aclosing(_responses(completion, preset, plain=False)) as source:
            async for part in source:
                yield part

    @override
    @normalize_adapter_errors("openai")
    @collect_response
    async def call_tools(
        self,
        messages: Iterable,
        tools: list,
        tool_choice: ToolChoice | None = None,
        **kwargs,
    ) -> UniResponse[str | None, list[ToolCall] | None]:
        if not tool_choice:
            choice: ChatCompletionToolChoiceOptionParam = "auto"
        elif isinstance(tool_choice, ToolFunctionSchema):
            choice = ChatCompletionNamedToolChoiceParam(
                function=OPENAI_Function(name=tool_choice.function.name),
                type=tool_choice.type,
            )
        else:
            choice = tool_choice
        messages = model_dump(messages)
        config: AmritaConfig = self.config
        preset: ModelPreset = self.preset
        preset_config: ModelConfig = preset.config
        base_url: str = preset.base_url
        key: str = preset.api_key
        model: str = preset.model
        client = openai.AsyncOpenAI(
            base_url=base_url,
            api_key=key,
            timeout=config.llm.llm_timeout,
        )
        _prepare_options(preset, kwargs)
        completion: ChatCompletion = await client.chat.completions.create(
            model=model,
            messages=messages,
            stream=False,
            tool_choice=choice,
            tools=_convert_tools(tools),
            top_p=preset_config.top_p,
            temperature=preset_config.temperature,
            **kwargs,
        )
        chat = _ChatResponse(preset, getattr(completion, "_request_id", None))
        chat.consume(completion, stream=False)
        return chat.finish(completion, stream=False, legacy=True)

    @override
    @normalize_adapter_errors("openai")
    async def call_embed(
        self, texts: Sequence[str], **kwargs
    ) -> Sequence[EmbeddingChunk]:
        """Embedding interface"""
        if isinstance(texts, str):
            raise ValueError(
                "Texts cannot be string, please pass a sequence of strings"
            )
        config: AmritaConfig = self.config
        preset: ModelPreset = self.preset

        base_url: str = preset.base_url
        key: str = preset.api_key
        model: str = preset.model
        client = openai.AsyncOpenAI(
            base_url=base_url,
            api_key=key,
            timeout=config.llm.llm_timeout,
        )
        response = await client.embeddings.create(
            input=list(texts), model=model, **kwargs
        )
        return [
            EmbeddingChunk.model_validate(i, from_attributes=True)
            for i in response.data
        ]

    @classmethod
    @normalize_adapter_errors("openai")
    async def fetch_models(cls, preset: ModelPreset) -> list[ModelInfo]:
        """List the models the endpoint advertises on ``/models``."""
        client = openai.AsyncOpenAI(
            base_url=preset.base_url,
            api_key=preset.api_key,
        )
        page = await client.models.list()
        return [ModelInfo.model_validate(item.model_dump()) for item in page.data]

    @staticmethod
    def get_adapter_protocol() -> tuple[str, str]:
        return "openai", "__main__"
