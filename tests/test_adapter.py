import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai import AsyncStream
from openai.types.chat.chat_completion import ChatCompletion
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from openai.types.chat.chat_completion_message import ChatCompletionMessage
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
)
from openai.types.chat.chat_completion_message_tool_call import (
    Function as ToolCallFunction,
)

from amrita_core.adapters import anthropic as anthropic_module
from amrita_core.adapters.anthropic import AnthropicAdapter
from amrita_core.adapters.openai import OpenAIAdapter
from amrita_core.config import AmritaConfig
from amrita_core.tools.models import ToolFunctionSchema
from amrita_core.types import ModelPreset, ToolCall, UniResponse

# A real 16x16 solid-red PNG, base64-encoded: small enough to inline, and verifiably an image.
_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAF0lEQVR4nGP4z8BAEiJN9aiGUQ1DSgMA"
    "kPn/Afnh+ngAAAAASUVORK5CYII="
)


class MockAsyncStream(AsyncStream):
    """Mock AsyncStream for testing"""

    def __init__(self, chunks):
        self.chunks = chunks
        self.response = MagicMock()
        self.response.headers = {}
        self.response.aclose = AsyncMock()

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.chunks:
            raise StopAsyncIteration
        return self.chunks.pop(0)


class TestOpenAIAdapter:
    """Test OpenAIAdapter functionality"""

    @pytest.fixture
    def adapter(self):
        """Create OpenAIAdapter instance with mock config and preset"""
        config = AmritaConfig()
        preset = ModelPreset(
            model="gpt-3.5-turbo",
            base_url="https://api.openai.com/v1",
            api_key="test-key",
        )
        return OpenAIAdapter(config=config, preset=preset)

    @pytest.fixture
    def mock_messages(self):
        """Create mock messages for testing"""
        return [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello!"},
        ]

    @pytest.mark.asyncio
    async def test_get_adapter_protocol(self):
        """Test get_adapter_protocol method"""
        protocol = OpenAIAdapter.get_adapter_protocol()
        assert protocol == ("openai", "__main__")

    @pytest.mark.asyncio
    async def test_call_api_non_streaming(self, adapter, mock_messages):
        """Test call_api with non-streaming response"""
        # Mock the OpenAI client response
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello there!"},
                        "finish_reason": "stop",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
                "usage": {
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                },
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_001")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            # Call the method
            results = []
            async for result in adapter.call_api(mock_messages):
                results.append(result)

            # Verify results
            assert len(results) == 2  # content + UniResponse
            assert results[0] == "Hello there!"
            assert isinstance(results[1], UniResponse)
            assert results[1].content == "Hello there!"
            assert results[1].usage is not None
            assert results[1].usage.prompt_tokens == 10

    @pytest.mark.asyncio
    async def test_call_api_non_streaming_empty_content(self, adapter, mock_messages):
        """Test call_api with non-streaming response that has empty content"""
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": None},
                        "finish_reason": "stop",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_002")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            results = []
            async for result in adapter.call_api(mock_messages):
                results.append(result)

            assert len(results) == 2
            assert results[0] == ""
            assert isinstance(results[1], UniResponse)
            assert results[1].content == ""

    @staticmethod
    def _stop_completion(text: str = "Hello there!") -> ChatCompletion:
        """Minimal non-streaming completion used by the ``stop`` regression tests."""
        completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-stop",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": text},
                        "finish_reason": "stop",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(completion, "_request_id", "req_mock_stop")
        return completion

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop", [None, []])
    async def test_call_api_omits_empty_stop(self, adapter, mock_messages, stop):
        """An unset ``stop`` must not reach the SDK: strict gateways reject ``stop=[]``."""
        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = self._stop_completion()
            mock_openai.return_value = mock_client

            async for _ in adapter.call_api(mock_messages, stop=stop):
                pass

            create_kwargs = mock_client.chat.completions.create.call_args.kwargs
            assert "stop" not in create_kwargs

    @pytest.mark.asyncio
    async def test_call_api_keeps_non_empty_stop(self, adapter, mock_messages):
        """A configured ``stop`` is still forwarded unchanged."""
        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = self._stop_completion()
            mock_openai.return_value = mock_client

            async for _ in adapter.call_api(mock_messages, stop=["\n\n"]):
                pass

            create_kwargs = mock_client.chat.completions.create.call_args.kwargs
            assert create_kwargs["stop"] == ["\n\n"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stop", [None, []])
    async def test_agentic_call_api_omits_empty_stop(
        self, adapter, mock_messages, stop
    ):
        """The agentic entry point shares the same rule: no empty ``stop`` on the wire."""
        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = self._stop_completion()
            mock_openai.return_value = mock_client

            async for _ in adapter.agentic_call_api(mock_messages, stop=stop):
                pass

            create_kwargs = mock_client.chat.completions.create.call_args.kwargs
            assert "stop" not in create_kwargs

    @pytest.mark.asyncio
    async def test_agentic_call_api_keeps_non_empty_stop(self, adapter, mock_messages):
        """A configured ``stop`` is forwarded by the agentic entry point too."""
        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = self._stop_completion()
            mock_openai.return_value = mock_client

            async for _ in adapter.agentic_call_api(mock_messages, stop=["\n\n"]):
                pass

            create_kwargs = mock_client.chat.completions.create.call_args.kwargs
            assert create_kwargs["stop"] == ["\n\n"]

    @pytest.mark.asyncio
    async def test_call_tools_auto_choice(self, adapter, mock_messages):
        """Test call_tools with auto tool choice"""
        # Mock tool call response
        mock_tool_call = ChatCompletionMessageToolCall(
            id="call_123",
            function=ToolCallFunction(
                name="test_function", arguments='{"param": "value"}'
            ),
            type="function",
        )
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": ChatCompletionMessage(
                            role="assistant", content=None, tool_calls=[mock_tool_call]
                        ),
                        "finish_reason": "tool_calls",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_003")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            # Call the method
            result = await adapter.call_tools(mock_messages, tools=[])

            # Verify result
            assert isinstance(result, UniResponse)
            # This turn's assistant content was None to begin with.
            assert result.content is None
            assert result.tool_calls is not None
            assert len(result.tool_calls) == 1
            assert isinstance(result.tool_calls[0], ToolCall)
            assert result.tool_calls[0].id == "call_123"
            assert result.tool_calls[0].function.name == "test_function"

    @pytest.mark.asyncio
    async def test_call_tools_specific_function_choice(self, adapter, mock_messages):
        """Test call_tools with specific function tool choice"""
        tool_schema = ToolFunctionSchema.model_validate(
            {
                "function": {
                    "name": "specific_function",
                    "description": "A test function",
                    "parameters": {"type": "object", "properties": {}},
                }
            }
        )
        mock_tool_call = ChatCompletionMessageToolCall(
            id="call_456",
            function=ToolCallFunction(
                name="specific_function", arguments='{"param": "test"}'
            ),
            type="function",
        )
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": ChatCompletionMessage(
                            role="assistant", content=None, tool_calls=[mock_tool_call]
                        ),
                        "finish_reason": "tool_calls",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_004")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            result = await adapter.call_tools(
                mock_messages, tools=[], tool_choice=tool_schema
            )

            assert isinstance(result, UniResponse)
            assert result.tool_calls is not None
            assert len(result.tool_calls) == 1
            assert result.tool_calls[0].function.name == "specific_function"

    @pytest.mark.asyncio
    async def test_call_tools_no_tool_calls(self, adapter, mock_messages):
        """Test call_tools when no tool calls are returned"""
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": ChatCompletionMessage(
                            role="assistant", content="No tools needed", tool_calls=None
                        ),
                        "finish_reason": "stop",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_005")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            result = await adapter.call_tools(mock_messages, tools=[])

            assert isinstance(result, UniResponse)
            # Text must survive even when the model requests no tool.
            assert result.content == "No tools needed"
            assert result.tool_calls is None

    @pytest.mark.asyncio
    async def test_call_api_unexpected_response_type(self, adapter, mock_messages):
        """Test call_api with unexpected response type"""
        adapter.preset.config.stream = False

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = "unexpected_string"
            mock_openai.return_value = mock_client

            with pytest.raises(RuntimeError, match="Received unexpected response type"):
                async for _ in adapter.call_api(mock_messages):
                    pass

    @pytest.mark.asyncio
    async def test_call_api_streaming_index_error(self, adapter, mock_messages):
        """Test call_api streaming with IndexError exception"""
        adapter.preset.config.stream = True

        # Create mock chunk that will cause IndexError (empty choices)
        chunk1 = ChatCompletionChunk(
            id="chatcmpl-123",
            choices=[],  # Empty choices list will cause IndexError
            created=1234567890,
            model="gpt-3.5-turbo",
            object="chat.completion.chunk",
        )

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_stream = MockAsyncStream([chunk1])
            mock_client.chat.completions.create.return_value = mock_stream
            mock_openai.return_value = mock_client

            results = []
            async for result in adapter.call_api(mock_messages):
                results.append(result)

            # Should handle IndexError gracefully and return empty response
            assert len(results) == 1  # Only UniResponse
            assert isinstance(results[0], UniResponse)
            assert results[0].content == ""

    @pytest.mark.asyncio
    async def test_call_tools_with_string_tool_choice(self, adapter, mock_messages):
        """Test call_tools with string tool choice to cover client creation path"""
        mock_completion = ChatCompletion.model_validate(
            {
                "id": "chatcmpl-123",
                "choices": [
                    {
                        "index": 0,
                        "message": ChatCompletionMessage(
                            role="assistant", content="No tools needed", tool_calls=None
                        ),
                        "finish_reason": "stop",
                    }
                ],
                "created": 1234567890,
                "model": "gpt-3.5-turbo",
                "object": "chat.completion",
            }
        )
        object.__setattr__(mock_completion, "_request_id", "req_mock_006")

        with patch("amrita_core.adapters.openai.openai.AsyncOpenAI") as mock_openai:
            mock_client = AsyncMock()
            mock_client.chat.completions.create.return_value = mock_completion
            mock_openai.return_value = mock_client

            # Pass a string as tool_choice to test the else branch
            result = await adapter.call_tools(
                mock_messages, tools=[], tool_choice="required"
            )

            assert isinstance(result, UniResponse)
            # Text must survive even when the model requests no tool.
            assert result.content == "No tools needed"
            assert result.tool_calls is None


class TestAnthropicModuleImport:
    """The module must import even when the optional Anthropic SDK is unusable.

    ``AnthropicFunctionSchema`` is declared before the SDK import and does not
    depend on it, so losing the SDK must cost only the adapter, not the schema.
    """

    @staticmethod
    def _load(blocked: dict[str, None]):
        spec = importlib.util.spec_from_file_location(
            "amrita_core.adapters._anthropic_probe",
            Path(anthropic_module.__file__),
        )
        assert spec is not None
        assert spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, blocked):
            spec.loader.exec_module(module)
        return module

    def test_schema_is_importable_without_the_sdk(self):
        module = self._load({"anthropic": None})
        assert getattr(module, "AnthropicFunctionSchema", None) is not None
        assert not hasattr(module, "AnthropicAdapter")

    def test_broken_sdk_installation_still_imports(self):
        module = self._load({"anthropic.types": None})
        assert getattr(module, "AnthropicFunctionSchema", None) is not None
        assert not hasattr(module, "AnthropicAdapter")


class TestAnthropicAdapter:
    """Test AnthropicAdapter functionality"""

    @pytest.fixture
    def anthropic_adapter(self):
        """Create AnthropicAdapter instance with mock config and preset"""
        config = AmritaConfig()
        preset = ModelPreset(
            model="claude-3-opus-20240229",
            base_url="https://api.anthropic.com",
            api_key="test-key",
        )
        return AnthropicAdapter(config=config, preset=preset)

    @pytest.fixture
    def simple_messages(self):
        """Create simple messages for testing"""
        return [
            {
                "role": "user",
                "content": "Hello!",
            },  # Remove system message for tool tests
        ]

    @pytest.fixture
    def messages_with_tool_calls(self):
        """Create messages with tool calls for testing"""
        return [
            {"role": "user", "content": "What's the weather?"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "New York"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                "content": "The weather is sunny, 75°F",
            },
        ]

    def test_get_adapter_protocol(self):
        """Test get_adapter_protocol method"""
        protocol = AnthropicAdapter.get_adapter_protocol()
        assert protocol == ("anthropic", "claude")

    def test_convert_content_to_blocks_text(self):
        """Test _convert_content_to_blocks with plain text"""
        content = "Hello world"
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        expected = [{"type": "text", "text": "Hello world"}]
        assert blocks == expected

    def test_convert_content_to_blocks_none(self):
        """Test _convert_content_to_blocks with None"""
        blocks = AnthropicAdapter._convert_content_to_blocks(None)
        assert blocks == []

    def test_convert_content_to_blocks_list_text(self):
        """Test _convert_content_to_blocks with list of text content"""
        content = [{"type": "text", "text": "Hello"}, {"type": "text", "text": "World"}]
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        expected = [
            {"type": "text", "text": "Hello"},
            {"type": "text", "text": "World"},
        ]
        assert blocks == expected

    def test_convert_content_to_blocks_list_image(self):
        """Test _convert_content_to_blocks with image content"""
        content = [
            {"type": "text", "text": "Hello"},
            {
                "type": "image_url",
                "image_url": {"url": "https://example.com/image.jpg"},
            },
        ]
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        expected = [
            {"type": "text", "text": "Hello"},
            {
                "type": "image",
                "source": {"type": "url", "url": "https://example.com/image.jpg"},
            },
        ]
        assert blocks == expected

    def test_convert_content_to_blocks_inline_image_becomes_base64_source(self):
        """A data URI must become a `base64` source, not a `url` source.

        The provider rejects a data URI sent as a `url` source, so passing the
        string through untouched loses the image entirely.
        """
        content = [
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{_PNG_B64}"},
            }
        ]
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        assert blocks == [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": _PNG_B64,
                },
            }
        ]

    def test_convert_content_to_blocks_inline_image_ignores_extra_parameters(self):
        """A data URI may carry parameters before the `base64` marker."""
        content = [
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:image/jpeg;charset=utf-8;base64,{_PNG_B64}"
                },
            }
        ]
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        assert blocks[0]["source"] == {
            "type": "base64",
            "media_type": "image/jpeg",
            "data": _PNG_B64,
        }

    def test_convert_content_to_blocks_inline_image_requires_media_type(self):
        """A data URI with no media type cannot be expressed as a base64 source."""
        content = [
            {"type": "image_url", "image_url": {"url": f"data:;base64,{_PNG_B64}"}}
        ]
        with pytest.raises(ValueError, match="missing its media type"):
            AnthropicAdapter._convert_content_to_blocks(content)

    def test_convert_content_to_blocks_inline_image_requires_base64(self):
        """A URL-encoded data URI is not something the provider accepts."""
        content = [{"type": "image_url", "image_url": {"url": "data:image/png,%89PNG"}}]
        with pytest.raises(ValueError, match="must be base64-encoded"):
            AnthropicAdapter._convert_content_to_blocks(content)

    def test_convert_content_to_blocks_inline_image_requires_payload(self):
        """An empty payload is rejected rather than sent as an empty image."""
        content = [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}}
        ]
        with pytest.raises(ValueError, match="carries no payload"):
            AnthropicAdapter._convert_content_to_blocks(content)

    def test_convert_content_to_blocks_image_url_as_plain_string(self):
        """A malformed `image_url` that is a bare string still converts."""
        content = [{"type": "image_url", "image_url": "https://example.com/x.png"}]
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        assert blocks == [
            {
                "type": "image",
                "source": {"type": "url", "url": "https://example.com/x.png"},
            }
        ]

    def test_convert_content_to_blocks_empty_list(self):
        """Test _convert_content_to_blocks with empty list returns default text block"""
        content = []
        blocks = AnthropicAdapter._convert_content_to_blocks(content)
        expected = [{"type": "text", "text": ""}]
        assert blocks == expected

    def test_convert_messages_system_only(self):
        """Test _convert_messages with only system message"""
        messages = [{"role": "system", "content": "You are an AI assistant."}]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [{"role": "system", "content": "You are an AI assistant."}]
        assert converted == expected

    def test_convert_messages_assistant_text_with_tool_calls(self):
        """Text produced alongside a tool call must survive conversion"""
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "Let me look that up.",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "lookup", "arguments": '{"q": "x"}'},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "name": "lookup",
                "content": "42",
            },
        ]

        converted = AnthropicAdapter._convert_messages(messages)

        assistant = next(m for m in converted if m["role"] == "assistant")
        blocks = cast(list[dict[str, Any]], assistant["content"])
        assert [b["type"] for b in blocks] == ["text", "tool_use"]
        assert blocks[0]["text"] == "Let me look that up."
        assert blocks[1]["name"] == "lookup"

    def test_convert_messages_user_text(self):
        """Test _convert_messages with user text message"""
        messages = [{"role": "user", "content": "Hello!"}]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [{"role": "user", "content": [{"type": "text", "text": "Hello!"}]}]
        assert converted == expected

    def test_convert_messages_user_list_content(self):
        """Test _convert_messages with user list content"""
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Hello"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "https://example.com/image.jpg"},
                    },
                ],
            }
        ]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Hello"},
                    {
                        "type": "image",
                        "source": {
                            "type": "url",
                            "url": "https://example.com/image.jpg",
                        },
                    },
                ],
            }
        ]
        assert converted == expected

    def test_convert_messages_assistant_no_tools(self):
        """Test _convert_messages with assistant message without tools"""
        messages = [{"role": "assistant", "content": "Hello there!"}]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {"role": "assistant", "content": [{"type": "text", "text": "Hello there!"}]}
        ]
        assert converted == expected

    def test_convert_messages_assistant_with_tools(self):
        """Test _convert_messages with assistant message with tool calls"""
        messages = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "New York"}',
                        },
                    }
                ],
            }
        ]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "name": "get_weather",
                        "input": {"location": "New York"},
                    }
                ],
            }
        ]
        assert converted == expected

    def test_convert_messages_tool_messages(self):
        """Test _convert_messages with tool messages (should be merged into user message)"""
        messages = [
            {"role": "user", "content": "What's the weather?"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "function": {
                            "name": "get_weather",
                            "arguments": '{"location": "New York"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                "content": "The weather is sunny, 75°F",
            },
        ]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "What's the weather?"}],
            },
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "name": "get_weather",
                        "input": {"location": "New York"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_bdrk_01K2K2K2K2K2K2K2K2K2K2",
                        "content": "The weather is sunny, 75°F",
                    }
                ],
            },
        ]
        assert converted == expected

    def test_convert_messages_mixed_roles(self):
        """Test _convert_messages with mixed roles including system"""
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello!"},
            {"role": "assistant", "content": "Hi there!"},
        ]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": [{"type": "text", "text": "Hello!"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "Hi there!"}]},
        ]
        assert converted == expected

    def test_convert_messages_system_with_list_content(self):
        """Test _convert_messages with system message containing list content"""
        messages = [
            {
                "role": "system",
                "content": [
                    {"type": "text", "text": "You are a helpful assistant."},
                    {"type": "text", "text": "Always be polite."},
                ],
            }
        ]
        converted = AnthropicAdapter._convert_messages(messages)
        expected = [
            {
                "role": "system",
                "content": "You are a helpful assistant.Always be polite.",
            }
        ]
        assert converted == expected

    def test_convert_tools_empty(self):
        """Test _convert_tools with empty tools list"""
        tools = []
        converted = AnthropicAdapter._convert_tools(tools)
        assert converted == []

    def test_convert_tools_single_tool(self):
        """Test _convert_tools with single tool"""
        from amrita_core.tools.models import (
            FunctionDefinitionSchema,
            FunctionParametersSchema,
        )

        tool_schema = ToolFunctionSchema(
            function=FunctionDefinitionSchema(
                name="get_weather",
                description="Get the current weather",
                parameters=FunctionParametersSchema.model_validate(
                    {
                        "type": "object",
                        "properties": {"location": {"type": "string"}},
                        "required": ["location"],
                    }
                ),
            ),
            strict=False,
        )
        converted = AnthropicAdapter._convert_tools([tool_schema])
        expected = [
            {
                "name": "get_weather",
                "description": "Get the current weather",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "location": {"type": "string", "description": "No description"}
                    },
                    "required": ["location"],
                },
                "strict": False,
            }
        ]
        assert converted == expected

    def test_convert_tools_strict_tool(self):
        """Test _convert_tools with strict tool"""
        from amrita_core.tools.models import (
            FunctionDefinitionSchema,
            FunctionParametersSchema,
        )

        tool_schema = ToolFunctionSchema(
            function=FunctionDefinitionSchema(
                name="calculate",
                description="Perform calculation",
                parameters=FunctionParametersSchema.model_validate(
                    {
                        "type": "object",
                        "properties": {"expression": {"type": "string"}},
                        "required": ["expression"],
                    }
                ),
            ),
            strict=True,
        )
        converted = AnthropicAdapter._convert_tools([tool_schema])
        expected = [
            {
                "name": "calculate",
                "description": "Perform calculation",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "expression": {
                            "type": "string",
                            "description": "No description",
                        }
                    },
                    "required": ["expression"],
                },
                "strict": True,
            }
        ]
        assert converted == expected

    def test_convert_tool_choice_none(self):
        """Test _convert_tool_choice with None"""
        choice = AnthropicAdapter._convert_tool_choice(None)
        expected = {"type": "auto"}
        assert choice == expected

    def test_convert_tool_choice_auto(self):
        """Test _convert_tool_choice with 'auto'"""
        choice = AnthropicAdapter._convert_tool_choice("auto")
        expected = {"type": "auto"}
        assert choice == expected

    def test_convert_tool_choice_none_string(self):
        """Test _convert_tool_choice with 'none'"""
        choice = AnthropicAdapter._convert_tool_choice("none")
        expected = {"type": "none"}
        assert choice == expected

    def test_convert_tool_choice_required(self):
        """Test _convert_tool_choice with 'required'"""
        choice = AnthropicAdapter._convert_tool_choice("required")
        expected = {"type": "any"}
        assert choice == expected

    def test_convert_tool_choice_specific_function(self):
        """Test _convert_tool_choice with specific ToolFunctionSchema"""
        tool_schema = ToolFunctionSchema.model_validate(
            {
                "function": {
                    "name": "get_weather",
                    "description": "Get weather",
                    "parameters": {"type": "object", "properties": {}},
                }
            }
        )
        choice = AnthropicAdapter._convert_tool_choice(tool_schema)
        expected = {"type": "tool", "name": "get_weather"}
        assert choice == expected

    def test_convert_tool_choice_invalid(self):
        """Test _convert_tool_choice with invalid choice raises ValueError"""
        with pytest.raises(ValueError, match="Invalid choice: invalid_choice"):
            AnthropicAdapter._convert_tool_choice("invalid_choice")  # pyright: ignore[reportArgumentType]

    @pytest.mark.asyncio
    async def test_call_api_non_streaming(self, anthropic_adapter, simple_messages):
        """Test call_api with non-streaming Anthropic response"""
        # Mock Anthropic client response
        from anthropic.types import TextBlock, Usage

        mock_message = MagicMock()
        mock_message.content = [TextBlock(text="Hello there!", type="text")]
        mock_message.usage = Usage(input_tokens=10, output_tokens=5)
        mock_message.model = "claude-3-opus-20240229"
        mock_message.stop_sequence = None
        mock_message.stop_reason = "end_turn"
        # Explicitly set _request_id to None so getattr() on MagicMock returns None
        mock_message._request_id = None

        with patch(
            "amrita_core.adapters.anthropic.anthropic.AsyncAnthropic"
        ) as mock_anthropic:
            mock_client = AsyncMock()
            mock_client.messages.create.return_value = mock_message
            mock_anthropic.return_value = mock_client

            # Disable streaming for this test
            anthropic_adapter.preset.config.stream = False

            results = []
            async for result in anthropic_adapter.call_api(simple_messages):
                results.append(result)

            assert len(results) == 2
            assert results[0] == "Hello there!"
            assert isinstance(results[1], UniResponse)
            assert results[1].content == "Hello there!"
            assert results[1].usage is not None
            assert results[1].usage.prompt_tokens == 10
            assert results[1].usage.completion_tokens == 5

    @pytest.mark.asyncio
    async def test_call_api_streaming(self, anthropic_adapter, simple_messages):
        """Test call_api with streaming Anthropic response"""
        from anthropic.types import TextBlock, Usage

        # Create event-like objects matching Anthropic SDK 0.84+ stream event types New SDK uses: event.type == "content_block_delta" + event.delta.type
        class MockDelta:
            def __init__(self, delta_type, text=None):
                self.type = delta_type
                self.text = text

        class MockEvent:
            def __init__(self, delta):
                self.type = "content_block_delta"
                self.delta = delta

        async def mock_events():
            yield MockEvent(MockDelta("text_delta", "Hello"))
            yield MockEvent(MockDelta("text_delta", " there!"))

        # Create a mock final message
        mock_final_message = MagicMock()
        mock_final_message.content = [TextBlock(text="Hello there!", type="text")]
        mock_final_message.usage = Usage(input_tokens=10, output_tokens=5)
        mock_final_message.model = "claude-3-opus-20240229"
        mock_final_message.stop_sequence = None
        mock_final_message.stop_reason = "end_turn"

        # Create a simple mock context manager with async iteration
        class SimpleMockContext:
            def __init__(self, events_gen, final_msg):
                self._events = events_gen
                self._final_msg = final_msg
                self.request_id = "req_test_123"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def __aiter__(self):
                return self._events()

            async def get_final_message(self):
                return self._final_msg

        # Directly mock the stream method to return our context manager (not async!)
        def mock_stream_method(**kwargs):
            return SimpleMockContext(mock_events, mock_final_message)

        with patch(
            "amrita_core.adapters.anthropic.anthropic.AsyncAnthropic"
        ) as mock_anthropic:
            mock_client = AsyncMock()
            mock_client.messages.stream = mock_stream_method
            mock_anthropic.return_value = mock_client

            # Enable streaming for this test
            anthropic_adapter.preset.config.stream = True

            results = []
            async for result in anthropic_adapter.call_api(simple_messages):
                results.append(result)

            assert len(results) == 3
            assert results[0] == "Hello"
            assert results[1] == " there!"
            assert isinstance(results[2], UniResponse)
            assert results[2].content == "Hello there!"
            assert results[2].usage is not None
            assert results[2].usage.prompt_tokens == 10
            assert results[2].usage.completion_tokens == 5

    @pytest.mark.asyncio
    async def test_call_api_streaming_empty_content(
        self, anthropic_adapter, simple_messages
    ):
        """Test call_api with streaming Anthropic response that has empty content"""
        from anthropic.types import TextBlock, Usage

        class MockDelta:
            def __init__(self, delta_type, text=None):
                self.type = delta_type
                self.text = text

        class MockEvent:
            def __init__(self, delta):
                self.type = "content_block_delta"
                self.delta = delta

        async def mock_events():
            yield MockEvent(MockDelta("text_delta", ""))

        mock_final_message = MagicMock()
        mock_final_message.content = [TextBlock(text="", type="text")]
        mock_final_message.usage = Usage(input_tokens=10, output_tokens=0)
        mock_final_message.model = "claude-3-opus-20240229"
        mock_final_message.stop_sequence = None
        mock_final_message.stop_reason = "end_turn"

        class SimpleMockContext:
            def __init__(self, events_gen, final_msg):
                self._events = events_gen
                self._final_msg = final_msg
                self.request_id = "req_test_123"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def __aiter__(self):
                return self._events()

            async def get_final_message(self):
                return self._final_msg

        def mock_stream_method(**kwargs):
            return SimpleMockContext(mock_events, mock_final_message)

        with patch(
            "amrita_core.adapters.anthropic.anthropic.AsyncAnthropic"
        ) as mock_anthropic:
            mock_client = AsyncMock()
            mock_client.messages.stream = mock_stream_method
            mock_anthropic.return_value = mock_client

            anthropic_adapter.preset.config.stream = True

            results = []
            async for result in anthropic_adapter.call_api(simple_messages):
                results.append(result)

            assert len(results) == 2
            assert results[0] == ""
            assert isinstance(results[1], UniResponse)
            assert results[1].content == ""
            assert results[1].usage is not None

    @pytest.mark.asyncio
    async def test_call_api_non_streaming_multiple_blocks(
        self, anthropic_adapter, simple_messages
    ):
        """Test call_api with non-streaming response containing multiple content blocks"""
        from anthropic.types import TextBlock, Usage

        # Mock Anthropic client response with multiple text blocks
        mock_message = MagicMock()
        mock_message.content = [
            TextBlock(text="First part", type="text"),
            TextBlock(text=" Second part", type="text"),
        ]
        mock_message.usage = Usage(input_tokens=15, output_tokens=10)
        mock_message.model = "claude-3-opus-20240229"
        mock_message.stop_sequence = None
        mock_message.stop_reason = "end_turn"
        # Explicitly set _request_id to None so getattr() on MagicMock returns None
        mock_message._request_id = None

        with patch(
            "amrita_core.adapters.anthropic.anthropic.AsyncAnthropic"
        ) as mock_anthropic:
            mock_client = AsyncMock()
            mock_client.messages.create.return_value = mock_message
            mock_anthropic.return_value = mock_client

            anthropic_adapter.preset.config.stream = False

            results = []
            async for result in anthropic_adapter.call_api(simple_messages):
                results.append(result)

            assert len(results) == 2
            assert results[0] == "First part Second part"
            assert isinstance(results[1], UniResponse)
            assert results[1].content == "First part Second part"
            assert results[1].usage is not None
            assert results[1].usage.prompt_tokens == 15
            assert results[1].usage.completion_tokens == 10

    @pytest.mark.asyncio
    async def test_call_tools_basic(self, anthropic_adapter, messages_with_tool_calls):
        """Test call_tools with basic tool call scenario"""
        # This would require mocking the Anthropic client's tool calling behavior For now, we'll focus on the message conversion parts which are the core logic

        # Test the message conversion that happens before calling the API
        converted_messages = AnthropicAdapter._convert_messages(
            messages_with_tool_calls
        )
        assert len(converted_messages) == 3
        assert converted_messages[0]["role"] == "user"
        assert converted_messages[1]["role"] == "assistant"
        assert (
            converted_messages[2]["role"] == "user"
        )  # tool results merged into user message

        # The actual API call would be tested with proper mocking in a real implementation For coverage purposes, we've tested all the helper methods thoroughly

    def test_usage_counts_the_cached_prefix(self):
        """The prompt is input + cache writes + cache reads, not just input.

        Anthropic reports those three buckets separately, and ``input_tokens``
        covers only the uncached tail. Reading it alone makes a cached
        conversation look like a few hundred tokens.
        """
        usage = anthropic_module._anthropic_usage(
            SimpleNamespace(
                input_tokens=243,
                output_tokens=19,
                cache_creation_input_tokens=384,
                cache_read_input_tokens=1536,
            )
        )
        assert usage.prompt_tokens == 243 + 384 + 1536
        assert usage.completion_tokens == 19
        assert usage.total_tokens == usage.prompt_tokens + 19
        assert usage.cache_creation == 384
        assert usage.cache_hit == 1536

    def test_usage_without_cache_details(self):
        """Providers that omit the cache fields still map cleanly."""
        usage = anthropic_module._anthropic_usage(
            SimpleNamespace(input_tokens=10, output_tokens=5)
        )
        assert usage.prompt_tokens == 10
        assert usage.total_tokens == 15
        assert usage.cache_creation is None
        assert usage.cache_hit is None


class TestOpenAIToolSerialization:
    """The SDK serializes pydantic models with exclude_unset, dropping defaults."""

    def test_tools_are_sent_as_complete_dicts(self):
        from amrita_core.adapters.openai import _convert_tools
        from amrita_core.tools.models import (
            FunctionDefinitionSchema,
            FunctionParametersSchema,
            ToolFunctionSchema,
        )

        tool = ToolFunctionSchema(
            function=FunctionDefinitionSchema(
                name="f",
                description="d",
                parameters=FunctionParametersSchema(
                    type="object", properties={}, required=[]
                ),
            ),
            strict=True,
        )
        converted = _convert_tools([tool])
        assert converted[0]["type"] == "function"
        assert converted[0]["function"].get("strict") is True
        # `type` must survive: the provider rejects a tool without it
        assert "type" in converted[0]
