# pyright: reportArgumentType=false
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types

from amrita_core.adapters.gemini import GeminiAdapter
from amrita_core.base.adapter import AdapterManager
from amrita_core.config import AmritaConfig
from amrita_core.contents import MessageWithMetadata
from amrita_core.exceptions import AdapterError
from amrita_core.tools.models import (
    FunctionDefinitionSchema,
    FunctionParametersSchema,
    FunctionPropertySchema,
    ToolFunctionSchema,
)
from amrita_core.types import (
    Message,
    ModelConfig,
    ModelPreset,
    ThinkingConfig,
    ToolResult,
    UniResponse,
)


def _preset(stream=False):
    return ModelPreset(
        protocol="gemini",
        model="gemini-test",
        api_key="test",
        config=ModelConfig(stream=stream),
        thinking_config=ThinkingConfig(thinking_type="enabled"),
    )


def _response(*parts, stream=False):
    return types.GenerateContentResponse(
        response_id="response-123",
        model_version="gemini-test-v1",
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=list(parts)),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10,
            candidates_token_count=4,
            thoughts_token_count=3,
            cached_content_token_count=2,
            total_token_count=17,
        ),
    )


def _client(response=None, stream=None):
    client = MagicMock()
    client.models.generate_content = AsyncMock(return_value=response)
    client.models.generate_content_stream = AsyncMock(return_value=stream)
    client.models.embed_content = AsyncMock()
    client.aclose = AsyncMock()
    return client


def _tool():
    return ToolFunctionSchema(
        function=FunctionDefinitionSchema(
            name="weather",
            description="Get weather",
            parameters=FunctionParametersSchema(
                type="object",
                properties={
                    "city": FunctionPropertySchema(type="string", description="City")
                },
            ),
        )
    )


async def _collect(generator):
    return [item async for item in generator]


def test_registration_and_message_conversion():
    assert AdapterManager().get_adapter("gemini") is GeminiAdapter
    contents, system = GeminiAdapter._convert_messages(
        [
            Message(role="system", content="Be helpful"),
            Message(
                role="user",
                content=[
                    {"type": "text", "text": "Describe"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,aW1hZ2U="},
                    },
                ],
            ),
            Message(
                role="assistant",
                content="Checking",
                reasoning_signature="c2ln",
                tool_calls=[
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {
                            "name": "weather",
                            "arguments": '{"city":"Paris"}',
                        },
                    }
                ],
            ),
            ToolResult(
                role="tool", name="weather", tool_call_id="call-1", content="Sunny"
            ),
        ]
    )
    assert system == ["Be helpful"]
    assert contents[0]["parts"][1]["inline_data"]["data"] == b"image"
    assert contents[1]["parts"][1]["thought_signature"] == b"sig"
    assert contents[2]["parts"][0]["function_response"]["id"] == "call-1"


@pytest.mark.asyncio
async def test_non_streaming_text_thinking_usage_and_request_id():
    response = _response(
        types.Part(text="Think", thought=True),
        types.Part(text="Hello"),
    )
    client = _client(response=response)
    adapter = GeminiAdapter(preset=_preset(), config=AmritaConfig())
    with patch.object(adapter, "_client", return_value=client):
        result = await _collect(adapter.call_api([Message(role="user", content="Hi")]))
    assert isinstance(result[0], MessageWithMetadata)
    assert result[1] == "Hello"
    final = result[-1]
    assert isinstance(final, UniResponse)
    assert final.content == "Hello"
    assert final.reasoning_content == "Think"
    assert final.usage is not None
    assert final.usage.total_tokens == 17
    assert final.usage.cache_hit == 2
    assert final.metadata.original_request_id == "response-123"
    assert final.metadata.stop_reason == "stop_sequence"
    config = client.models.generate_content.await_args.kwargs["config"]
    assert config["thinking_config"]["include_thoughts"] is True
    client.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_streaming_tools_are_not_automatically_executed():
    chunks = [
        types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(parts=[types.Part(text="I will check")])
                )
            ]
        ),
        _response(
            types.Part(
                function_call=types.FunctionCall(
                    id="id-1", name="weather", args={"city": "Paris"}
                ),
                thought_signature=b"signature",
            )
        ),
    ]

    async def stream():
        for chunk in chunks:
            yield chunk

    client = _client(stream=stream())
    adapter = GeminiAdapter(preset=_preset(stream=True), config=AmritaConfig())
    with patch.object(adapter, "_client", return_value=client):
        result = await _collect(
            adapter.agentic_call_api(
                [Message(role="user", content="Weather?")], [_tool()], "required"
            )
        )
    assert result[0] == "I will check"
    assert result[-1].content == "I will check"
    assert result[-1].tool_calls[0].id == "id-1"
    assert result[-1].tool_calls[0].function.arguments == '{"city": "Paris"}'
    assert result[-1].reasoning_signature == "c2lnbmF0dXJl"
    config = client.models.generate_content_stream.await_args.kwargs["config"]
    assert config["automatic_function_calling"]["disable"] is True
    assert config["tools"][0]["function_declarations"][0]["name"] == "weather"
    assert config["tool_config"]["function_calling_config"]["mode"] == "ANY"


@pytest.mark.asyncio
async def test_call_tools_returns_content_with_calls():
    client = _client(
        response=_response(
            types.Part(function_call=types.FunctionCall(name="weather", args={}))
        )
    )
    adapter = GeminiAdapter(preset=_preset(), config=AmritaConfig())
    with patch.object(adapter, "_client", return_value=client):
        result = await adapter.call_tools(
            [Message(role="user", content="Weather")], [_tool()]
        )
    assert result.tool_calls[0].id == "gemini-call-0"
    assert result.tool_calls[0].function.name == "weather"


@pytest.mark.asyncio
async def test_embeddings_and_rejects_plain_string():
    response = types.EmbedContentResponse(
        embeddings=[
            types.ContentEmbedding(values=[0.1, 0.2]),
            types.ContentEmbedding(values=[0.3]),
        ]
    )
    client = _client()
    client.models.embed_content.return_value = response
    adapter = GeminiAdapter(preset=_preset(), config=AmritaConfig())
    with patch.object(adapter, "_client", return_value=client):
        result = await adapter.call_embed(
            ["one", "two"], task_type="RETRIEVAL_DOCUMENT"
        )
        with pytest.raises(AdapterError, match="sequence of strings"):
            await adapter.call_embed("not-a-sequence")
    assert [item.embedding for item in result] == [[0.1, 0.2], [0.3]]
    assert [item.index for item in result] == [0, 1]
    assert client.models.embed_content.await_args.kwargs["config"] == {
        "task_type": "RETRIEVAL_DOCUMENT"
    }


@pytest.mark.asyncio
async def test_fetch_models():
    class Models:
        def __init__(self):
            self.aclose = AsyncMock()

        async def list(self):
            async def items():
                yield types.Model(
                    name="models/gemini-test",
                    display_name="Gemini Test",
                    input_token_limit=1000,
                    output_token_limit=100,
                )

            return items()

    with patch(
        "amrita_core.adapters.gemini.GeminiAdapter._client",
        return_value=MagicMock(models=Models(), aclose=AsyncMock()),
    ):
        models = await GeminiAdapter.fetch_models(_preset())
    assert models[0].id == "models/gemini-test"
    assert models[0].context_window == 1000
