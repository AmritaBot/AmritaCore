"""Responses protocol: rich output and endpoint-independent completion semantics."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from amrita_core.adapters.openai_responses import OpenAIResponsesAdapter
from amrita_core.config import AmritaConfig
from amrita_core.metrics import ResponseMetricsCollector
from amrita_core.types import ModelPreset, UniResponse


def _adapter(stream: bool = False):
    preset = ModelPreset(model="requested", protocol="openai-responses")
    preset.config.stream = stream
    return OpenAIResponsesAdapter(preset, AmritaConfig())


def _raw(*output, **kwargs):
    return NS(
        id="resp_1",
        model="actual",
        created_at=1700000000,
        service_tier="default",
        output=output,
        **kwargs,
    )


def _mock(adapter, value):
    client = NS(responses=NS(create=AsyncMock(return_value=value)))
    return patch.object(adapter, "_client", return_value=client)


class Stream:
    response = NS(headers={"x-request-id": "req_http"})

    def __init__(self, *events):
        self.events = events

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def __aiter__(self):
        for event in self.events:
            yield event


@pytest.mark.asyncio
async def test_native_image_tool_raw_and_usage_timings():
    adapter = _adapter(True)
    tools = [{"type": "image_generation", "output_format": "png"}]
    raw = _raw(
        NS(type="image_generation_call", id="img", result="image", output_format="png"),
        status="completed",
    )
    stream = Stream(
        NS(type="response.created", timings={"predicted_per_second": 31.5}),
        NS(type="response.completed", response=raw),
    )
    with (
        _mock(adapter, stream) as client,
        ResponseMetricsCollector(include_raw_response=True),
    ):
        result = [chunk async for chunk in adapter.call_api([], tools=tools)][-1]
    assert client.return_value.responses.create.call_args.kwargs["tools"] == tools
    assert isinstance(result, UniResponse)
    assert result.images[0].data == "image"
    assert not result.tool_calls
    assert result.metrics.tokens_per_second == 31.5
    assert result.metrics.tokens_per_second_source == "provider"
    assert result.raw_response is raw
    assert "raw_response" not in result.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["legacy", "plain", "agentic", "stream"])
async def test_ordered_snapshot_and_metadata(path):
    adapter = _adapter(path == "stream")
    raw = _raw(
        NS(
            type="reasoning",
            id="r",
            encrypted_content="cipher",
            summary=[NS(text="summary")],
        ),
        NS(type="web_search_call", id="w", action={"query": "weather"}),
        NS(
            type="message",
            id="m",
            content=[
                NS(
                    type="output_text",
                    text="hello",
                    annotations=[
                        NS(
                            type="url_citation",
                            url="https://example.org",
                            start_index=0,
                            end_index=5,
                        )
                    ],
                    logprobs=[NS(token="hello", logprob=-0.5)],
                )
            ],
        ),
        NS(
            type="image_generation_call",
            id="i",
            result="image-data",
            size="512x256",
            output_format="webp",
        ),
        NS(type="mcp_call", id="c", name="server", arguments="{}", output="done"),
        NS(type="new_vendor_block", id="n", extra=True),
        NS(type="message", content=[NS(type="output_text", text="!")]),
        status="completed",
        _request_id="req_http",
        usage=NS(
            input_tokens=10,
            output_tokens=4,
            input_tokens_details=NS(cached_tokens=0),
            output_tokens_details=NS(reasoning_tokens=2),
        ),
    )
    stream = Stream(
        NS(type="response.output_text.delta", delta="hello"),
        NS(type="response.output_item.done", item=raw.output[3], output_index=3),
        NS(type="response.completed", response=raw),
    )
    with _mock(adapter, stream if path == "stream" else raw):
        if path == "legacy":
            result = await adapter.call_tools([], [])
        else:
            method = adapter.call_api if path == "plain" else adapter.agentic_call_api
            result = [chunk async for chunk in method([])][-1]
    assert isinstance(result, UniResponse)
    assert result.content == "hello!"
    assert result.reasoning_content == "summary"
    assert result.reasoning_signature
    assert "cipher" in result.reasoning_signature
    assert result.output_items
    assert [i.type for i in result.output_items] == [
        "reasoning",
        "server_tool_call",
        "text",
        "image",
        "server_tool_call",
        "server_tool_result",
        "unknown",
        "text",
    ]
    assert result.tool_calls is None
    assert result.logprobs
    assert result.logprobs.content
    assert result.logprobs.content[0].token == "hello"
    assert result.citations
    assert result.citations[0].url == "https://example.org"
    (image,) = result.images
    assert (image.width, image.height, image.mime_type, image.data) == (
        512,
        256,
        "image/webp",
        "image-data",
    )
    assert "image-data" not in result.model_dump_json()
    assert result.usage
    assert result.usage.cache_hit == 0
    assert result.usage.reasoning_tokens == 2
    assert result.usage.total_tokens == 14
    assert result.metadata.response_id == "resp_1"
    assert result.metadata.original_request_id == "req_http"
    assert result.metadata.requested_model == "requested"
    assert result.metadata.model == "actual"
    assert result.metadata.stop_reason == "end_turn"
    assert result.metadata.created_at
    assert result.metadata.created_at.timestamp() == 1700000000


@pytest.mark.asyncio
async def test_partial_stream_image_and_refusal_without_snapshot():
    adapter = _adapter(True)
    stream = Stream(
        NS(type="response.output_text.delta", delta="", output_index=0),
        NS(
            type="response.image_generation_call.partial_image",
            partial_image_b64="old",
            output_index=1,
        ),
        NS(
            type="response.image_generation_call.partial_image",
            partial_image_b64="new",
            output_index=1,
        ),
        NS(type="response.refusal.delta", delta="no", output_index=2),
        NS(type="response.output_text.delta", delta="hello", output_index=0),
        NS(type="response.completed", response=_raw(status="completed")),
    )
    with (
        _mock(adapter, stream),
        patch("amrita_core.adapters.openai_responses.mark_output") as mark,
    ):
        result = [chunk async for chunk in adapter.call_api([])][-1]
    assert mark.call_count == 4
    assert isinstance(result, UniResponse)
    assert result.content == "hello"
    assert result.images[0].data == "new"
    assert result.refusal == "no"
    assert result.metadata.stop_reason == "refusal"
    assert result.metadata.original_request_id == "req_http"
    assert result.output_items
    assert [i.type for i in result.output_items] == [
        "text",
        "image",
        "refusal",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_reason", "reason"),
    [
        ("content_filter", "content_filter"),
        ("max_output_tokens", "max_tokens"),
        ("custom", "other"),
        (None, None),
    ],
)
async def test_incomplete_is_not_always_max_tokens(raw_reason, reason):
    adapter = _adapter()
    raw = _raw(status="incomplete", incomplete_details=NS(reason=raw_reason))
    with _mock(adapter, raw):
        result = await adapter.call_tools([], [])
    assert result.metadata.stop_reason == reason
    assert result.metadata.raw_stop_reason == raw_reason
    assert result.is_incomplete
    if reason == "content_filter":
        assert result.safety
        assert result.safety.blocked
