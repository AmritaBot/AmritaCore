from unittest.mock import AsyncMock, MagicMock, patch

import openai
import pytest
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk

from amrita_core.adapters.openai import OpenAIAdapter
from amrita_core.config import AmritaConfig
from amrita_core.exceptions import AdapterRequestError
from amrita_core.metrics import ResponseMetricsCollector
from amrita_core.types import ModelPreset, UniResponse

pytestmark = pytest.mark.asyncio


def _adapter(*, stream=False):
    preset = ModelPreset(
        model="m", provider="deepseek", base_url="https://example.org", api_key="fake"
    )
    preset.config.stream = stream
    return OpenAIAdapter(preset, AmritaConfig())


def _mock(raw):
    client = AsyncMock()
    client.chat.completions.create.return_value = raw
    return patch("amrita_core.adapters.openai.openai.AsyncOpenAI", return_value=client)


class _Stream(openai.AsyncStream):
    def __init__(self, chunks):
        self.response = MagicMock(
            headers={"x-ds-trace-id": "trace"}, aclose=AsyncMock()
        )
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield ChatCompletionChunk.model_validate(
                {
                    "id": "chatcmpl-123",
                    "created": 100,
                    "model": "m1",
                    "object": "chat.completion.chunk",
                    **chunk,
                }
            )


@pytest.mark.parametrize("agentic", [False, True])
async def test_usage_only_and_metadata(agentic):
    adapter = _adapter(stream=True)
    call = adapter.agentic_call_api if agentic else adapter.call_api
    stream = _Stream(
        [
            {"choices": []},
            {"choices": [{"index": 0, "delta": {"role": "assistant"}}]},
            {"choices": [{"index": 0, "delta": {"reasoning_content": "think"}}]},
            {"choices": [{"index": 0, "delta": {"content": "ok"}}]},
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "timings": {"predicted_per_second": 125},
            },
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 13,
                    "completion_tokens": 7,
                    "total_tokens": 20,
                    "prompt_cache_hit_tokens": 0,
                    "prompt_cache_miss_tokens": 13,
                    "completion_tokens_details": {"reasoning_tokens": 6},
                },
            },
        ]
    )
    with (
        _mock(stream),
        ResponseMetricsCollector(include_raw_response=True),
        patch("amrita_core.adapters.openai.mark_output") as emitted,
    ):
        result = [part async for part in call([])][-1]
    assert emitted.call_count == 2
    assert isinstance(result, UniResponse)
    assert result.metrics.tokens_per_second == 125
    assert result.metrics.tokens_per_second_source == "provider"
    assert result.raw_response
    assert not result.raw_response.choices
    assert result.reasoning_content == "think"
    assert result.content == "ok"
    assert result.usage is not None
    assert (
        result.usage.cache_hit,
        result.usage.cache_miss,
        result.usage.reasoning_tokens,
    ) == (0, 13, 6)
    assert result.metadata.response_id == "chatcmpl-123"
    assert result.metadata.original_request_id == "trace"
    assert result.metadata.stop_reason == "end_turn"
    assert result.metadata.raw_stop_reason == "stop"
    assert result.metadata.provider == "deepseek"


@pytest.mark.parametrize("stream", [True, False])
async def test_chat_to_anthropic_signed_replay(stream):
    from amrita_core.adapters.anthropic import AnthropicAdapter
    from amrita_core.libchat import _validate_msg_list
    from amrita_core.types import Message, ThinkingConfig

    if stream:
        raw = _Stream(
            [
                {"choices": [{"index": 0, "delta": delta}]}
                for delta in [
                    {"reasoning_content": "probe"},
                    {"reasoning_signature": "sig"},
                    {"reasoning_signature": "-abc"},
                    {"content": "reply"},
                ]
            ]
        )
    else:
        raw = ChatCompletion.model_validate(
            {
                "id": "r",
                "model": "m",
                "created": 100,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "reply",
                            "reasoning": "probe",
                            "reasoning_signature": "sig-abc",
                        },
                    }
                ],
            }
        )
    with _mock(raw):
        response = [
            chunk async for chunk in _adapter(stream=stream).agentic_call_api([])
        ][-1]
    assert isinstance(response, UniResponse)
    msg = Message(
        role="assistant",
        content=response.content,
        reasoning_content=response.reasoning_content,
        reasoning_signature=response.reasoning_signature,
    )

    def replay(mode):
        messages = _validate_msg_list(
            [msg], ThinkingConfig(thinking_type="enabled", content_mode=mode)
        )
        return AnthropicAdapter._convert_messages([m.model_dump() for m in messages])[
            0
        ]["content"]

    assert replay("never") == [{"type": "text", "text": "reply"}]
    assert replay("optional") == [
        {"type": "thinking", "thinking": "probe", "signature": "sig-abc"},
        {"type": "text", "text": "reply"},
    ]


async def test_multiple_candidates_rejected_before_request():
    with _mock(None) as client, pytest.raises(AdapterRequestError, match="n=1"):
        await _adapter().call_tools([], [], n=2)
    client.return_value.chat.completions.create.assert_not_awaited()


async def test_agentic_tool_fragments():
    stream = _Stream(
        [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "id": "call",
                                    "index": 0,
                                    "function": {"name": "clock", "arguments": "{"},
                                }
                            ]
                        },
                    }
                ]
            },
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [{"index": 0, "function": {"arguments": "}"}}]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]
    )
    with _mock(stream):
        result = [part async for part in _adapter(stream=True).agentic_call_api([])][-1]
    assert isinstance(result, UniResponse)
    assert result.tool_calls
    assert result.tool_calls[0].function.arguments == "{}"
    assert result.output_items
    assert result.output_items[0].type == "tool_call"


@pytest.mark.parametrize("legacy", [False, True])
async def test_complete_media_usage_and_annotations(legacy):
    completion = ChatCompletion.model_validate(
        {
            "id": "chatcmpl-1",
            "model": "model1",
            "created": 100,
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "Hi",
                        "annotations": [
                            {
                                "type": "url_citation",
                                "url_citation": {
                                    "url": "https://example.org",
                                    "title": "ex",
                                    "start_index": 0,
                                    "end_index": 2,
                                },
                            }
                        ],
                        "images": [
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,QQ=="},
                            }
                        ],
                        "audio": {
                            "id": "a",
                            "expires_at": 200,
                            "data": "Qg==",
                            "transcript": "hi",
                        },
                    },
                    "logprobs": {
                        "content": [
                            {"token": "Hi", "logprob": -0.1, "top_logprobs": []}
                        ]
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 6,
                "total_tokens": 9,
                "completion_tokens": 3,
                "prompt_tokens_details": {"cached_tokens": 3},
                "completion_tokens_details": {"audio_tokens": 1},
            },
        }
    )
    with _mock(completion):
        result = (
            await _adapter().call_tools([], [])
            if legacy
            else [part async for part in _adapter().call_api([])][-1]
        )
    assert isinstance(result, UniResponse)
    assert result.usage
    assert result.usage.cache_hit == 3
    assert result.usage.audio_output_tokens == 1
    assert result.images[0].data == "QQ=="
    assert result.audios[0].data == "Qg=="
    assert result.citations
    assert result.citations[0].title == "ex"
    assert result.logprobs
    assert result.logprobs.content
    assert result.logprobs.content[0].token == "Hi"


async def test_refusal_is_not_filtering():
    stream = _Stream(
        [
            {
                "choices": [
                    {"index": 0, "delta": {"refusal": "No"}, "finish_reason": "stop"}
                ]
            }
        ]
    )
    with _mock(stream):
        result = [part async for part in _adapter(stream=True).call_api([])][-1]
    assert isinstance(result, UniResponse)
    assert result.refusal == "No"
    assert result.metadata.stop_reason == "refusal"
    stream = _Stream(
        [{"choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}]}]
    )
    with _mock(stream):
        result = [part async for part in _adapter(stream=True).call_api([])][-1]
    assert isinstance(result, UniResponse)
    assert result.safety
    assert result.safety.blocked
    assert result.metadata.stop_reason == "content_filter"
