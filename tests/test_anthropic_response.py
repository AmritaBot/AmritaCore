"""Anthropic SDK response normalization across all three entry points."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from anthropic.types import TextBlock, ToolUseBlock

from amrita_core.adapters.anthropic import AnthropicAdapter
from amrita_core.config import AmritaConfig
from amrita_core.types import ModelPreset, UniResponse


def _adapter(stream=False):
    preset = ModelPreset(
        model="claude", api_key="test", base_url="https://api.anthropic.com"
    )
    preset.config.stream = stream
    return AnthropicAdapter(preset, AmritaConfig())


def _snapshot():
    return NS(
        id="msg_1",
        _request_id="req_1",
        model="claude-resolved",
        stop_reason="tool_use",
        tokens_per_second=37.5,
        content=[
            NS(type="thinking", thinking="一", signature="sig1"),
            NS(type="redacted_thinking", data="opaque"),
            NS(type="thinking", thinking="two", signature="sig2"),
            NS(type="server_tool_use", name="web_search", id="srv_1", input={}),
            NS(type="web_search_tool_result", tool_use_id="srv_1", content=[]),
            NS(
                type="text",
                text="Result",
                citations=[
                    NS(
                        type="web_search_result_location",
                        url="https://example.org",
                        cited_text="source",
                    )
                ],
            ),
            NS(type="container_upload", file_id="file_1"),
            NS(type="future_block", extra=123),
            ToolUseBlock(
                type="tool_use", name="local", id="local_1", input={"q": "foo"}
            ),
        ],
        usage=NS(
            input_tokens=5,
            output_tokens=10,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=30,
            cache_creation=NS(
                ephemeral_5m_input_tokens=10, ephemeral_1h_input_tokens=20
            ),
            server_tool_use=NS(web_search_requests=1, web_fetch_requests=0),
            output_tokens_details=NS(thinking_tokens=6),
            service_tier="priority",
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stream", "agentic", "legacy"])
async def test_anthropic_output_items(mode):
    adapter = _adapter(stream=mode == "stream")
    message = _snapshot()
    with (
        patch("amrita_core.adapters.anthropic.anthropic.AsyncAnthropic") as client,
        patch("amrita_core.adapters.anthropic.mark_output") as mark,
    ):
        messages = client.return_value.messages
        messages.create = AsyncMock(return_value=message)
        stream = MagicMock(request_id="req_stream")
        messages.stream.return_value.__aenter__.return_value = stream
        stream.get_final_message = AsyncMock(return_value=message)
        stream.__aiter__.return_value = [
            NS(type="message_start"),
            NS(type="content_block_delta", delta=NS(type="text_delta", text="")),
            NS(
                type="content_block_delta",
                delta=NS(type="thinking_delta", thinking="一"),
            ),
            NS(
                type="content_block_delta",
                delta=NS(type="signature_delta", signature="sig1"),
            ),
            NS(type="content_block_delta", delta=NS(type="text_delta", text="Result")),
            NS(
                type="content_block_delta",
                delta=NS(type="input_json_delta", partial_json="{}"),
            ),
        ]
        if mode == "legacy":
            result = await adapter.call_tools([], [])
        else:
            result = [chunk async for chunk in adapter.agentic_call_api([])][-1]
    assert isinstance(result, UniResponse)
    assert mark.call_count == (3 if mode == "stream" else 0)
    assert result.metrics.is_stream == (mode == "stream")
    assert result.metrics.tokens_per_second == 37.5
    assert result.metadata.response_id == "msg_1"
    assert result.metadata.original_request_id == (
        "req_stream" if mode == "stream" else "req_1"
    )
    assert result.metadata.provider == "anthropic"
    assert result.metadata.service_tier == "priority"
    assert result.usage
    assert result.usage.total_tokens == 145
    assert result.usage.cache_creation_5m == 10
    assert result.usage.cache_creation_1h == 20
    assert result.usage.reasoning_tokens == 6
    assert result.usage.server_tool_usage == {
        "web_search_requests": 1,
        "web_fetch_requests": 0,
    }
    assert result.content == "Result"
    assert result.citations
    assert result.citations[0].text == "source"
    assert result.files[0].file_id == "file_1"
    assert result.output_items
    assert [item.type for item in result.output_items] == [
        "reasoning",
        "reasoning",
        "reasoning",
        "server_tool_call",
        "server_tool_result",
        "text",
        "file",
        "unknown",
        "tool_call",
    ]
    assert result.tool_calls
    assert [call.id for call in result.tool_calls] == ["local_1"]
    assert result.reasoning_content == "一two"
    replay = adapter._convert_messages([result.model_dump()])[0]["content"]
    assert list(replay)[:3] == [vars(block) for block in message.content[:3]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("model_context_window_exceeded", "context_length"),
        ("future", "other"),
        ("refusal", "refusal"),
    ],
)
async def test_anthropic_stop_reason(raw, normalized):
    adapter = _adapter()
    message = _snapshot()
    message.content = [TextBlock(type="text", text="reply")]
    message.stop_reason = raw
    message.stop_details = NS(category="policy", explanation="denied")
    with patch("amrita_core.adapters.anthropic.anthropic.AsyncAnthropic") as client:
        client.return_value.messages.create = AsyncMock(return_value=message)
        response = [chunk async for chunk in adapter.call_api([])][-1]
    assert isinstance(response, UniResponse)
    assert response.metadata.stop_reason == normalized
    assert response.metadata.raw_stop_reason == raw
    if raw == "refusal":
        assert response.refusal == "denied"
        assert response.safety
        assert response.safety.block_reason == "policy"
    elif normalized == "context_length":
        assert response.metadata.status == "incomplete"


@pytest.mark.parametrize(
    "signature",
    [
        '{"provider":"openai-responses","items":[]}',
        "{bad",
        '{"provider":"anthropic","items":[{"length":4,"signature":"abc"}]}',
    ],
)
def test_anthropic_foreign_and_invalid_signatures(signature):
    messages = AnthropicAdapter._convert_messages(
        [
            {
                "role": "assistant",
                "content": "ok",
                "reasoning_content": "x",
                "reasoning_signature": signature,
            }
        ]
    )
    assert messages[0]["content"] == [{"type": "text", "text": "ok"}]


def test_unsigned_reasoning_is_not_promoted_to_visible_text():
    msg = {"role": "assistant", "reasoning_content": "probe", "content": ""}
    assert AnthropicAdapter._convert_messages([msg]) == []
    msg["content"] = "answer"
    assert AnthropicAdapter._convert_messages([msg])[0]["content"] == [
        {"type": "text", "text": "answer"}
    ]
