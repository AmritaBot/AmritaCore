"""Gateway integration: real workflow, stubbed provider, no network."""

from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest

from amrita_core import AmritaConfig, ChatObject
from amrita_core.adapters.openai_responses import OpenAIResponsesAdapter
from amrita_core.base.adapter import AdapterManager
from amrita_core.libchat import agentic_call_completion, call_completion, tools_caller
from amrita_core.metrics import current_collector
from amrita_core.types import Message, ModelPreset, UniResponse
from amrita_core.usage import SessionUsageProxy

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _register_adapter(monkeypatch):
    # Other suites exercise clearing and replacing the process-wide registry.
    monkeypatch.setitem(
        AdapterManager().get_adapters(), "openai-responses", OpenAIResponsesAdapter
    )


def _raw():
    return NS(
        id="resp-1",
        _request_id="http-1",
        status="completed",
        model="actual",
        timings={"predicted_per_second": 42},
        usage=NS(
            input_tokens=7,
            output_tokens=12,
            total_tokens=19,
            output_tokens_details={"image_tokens": 12},
        ),
        output=[
            NS(
                type="image_generation_call",
                id="img",
                result="INLINE_IMAGE",
                output_format="png",
            )
        ],
    )


async def test_chat_delivers_image_without_persisting_payload():
    config = AmritaConfig()
    config.response.include_raw_response = True
    config.builtin.tool_calling_mode = "none"
    raw = _raw()
    client = NS(responses=NS(create=AsyncMock(return_value=raw)))
    chat = ChatObject(
        train={"role": "system", "content": "draw"},
        user_input="cat",
        session_id="image-output",
        config=config,
        preset=ModelPreset(
            protocol="openai-responses", model="alias", provider="example"
        ),
    )
    with patch.object(OpenAIResponsesAdapter, "_client", return_value=client):
        await chat.begin()
    assert chat.get_exception() is None
    result = chat.response
    assert result is not None
    assert result.images[0].data == "INLINE_IMAGE"
    assert result.metadata.requested_model == "alias"
    assert result.metadata.provider == "example"
    assert result.metrics.tokens_per_second == 42
    assert result.metrics.ttft_ms is None
    assert result.raw_response is raw
    assert "INLINE_IMAGE" not in chat.data.model_dump_json()
    assert chat.usage is not None
    (record,) = chat.usage.records
    assert record.request_id == "http-1"
    assert record.response_id == "resp-1"
    assert record.image_output_tokens == 12


async def test_hook_replacement_drops_original_output_and_raw_snapshot():
    config = AmritaConfig()
    config.response.include_raw_response = True
    config.builtin.tool_calling_mode = "none"
    raw = _raw()
    raw.output = [
        NS(type="message", content=[NS(type="output_text", text=config.cookie.cookie)])
    ]
    client = NS(responses=NS(create=AsyncMock(return_value=raw)))
    chat = ChatObject(
        train={"role": "system", "content": "test"},
        user_input="test",
        session_id="hook-output",
        config=config,
        preset=ModelPreset(protocol="openai-responses"),
    )
    with patch.object(OpenAIResponsesAdapter, "_client", return_value=client):
        await chat.begin()
    assert chat.get_exception() is None
    result = chat.response
    assert result is not None
    assert result.raw_response is None
    assert config.cookie.cookie not in result.model_dump_json()
    assert config.cookie.cookie not in chat.data.model_dump_json()


@pytest.mark.parametrize("gateway", [call_completion, agentic_call_completion])
async def test_attempt_isolation_and_early_close(gateway):
    preset = ModelPreset(protocol="mock")
    preset.config.stream = True
    config = AmritaConfig()
    collectors = []
    closed = []

    async def provider():
        collectors.append(current_collector())
        if len(collectors) == 1:
            raise RuntimeError("try replacement")
        try:
            yield "hello"
            assert current_collector() is collectors[-1]
            yield UniResponse(content="hello", tool_calls=None)
        finally:
            closed.append(True)

    with (
        patch("amrita_core.libchat._call_with_reflection", return_value=provider),
        patch(
            "amrita_core.libchat._fire_fallback",
            return_value=preset.model_copy(update={"name": "backup"}),
        ),
    ):
        stream = gateway(
            [Message(role="user", content="hello")], preset=preset, config=config
        )
        assert await anext(stream) == "hello"
        assert current_collector() is None
        result = await anext(stream)
        assert result.metrics.fallback_count == 1
        assert result.metadata.preset_name == "backup"
        assert result.metrics.client_ttft_ms is not None
        assert collectors[0] is not collectors[1]
        await stream.aclose()
        assert closed == [True]
        with pytest.raises(ValueError, match="one candidate"):
            await anext(gateway([], preset=preset, config=config, n=2))


async def test_legacy_tools_disable_metrics_but_keep_ledger():
    config = AmritaConfig()
    config.response.collect_metrics = False
    usage = SessionUsageProxy("s", "r")
    client = NS(responses=NS(create=AsyncMock(return_value=_raw())))
    with patch.object(OpenAIResponsesAdapter, "_client", return_value=client):
        result = await tools_caller(
            [Message(role="user", content="cat")],
            [],
            preset=ModelPreset(protocol="openai-responses"),
            config=config,
            usage=usage,
        )
    assert result.has_images
    assert result.raw_response is None
    assert result.metrics.tokens_per_second is None
    assert result.metrics.client_latency_ms is None
    assert len(usage.records) == 1


async def test_direct_adapter_uses_its_config_and_closes_stream():
    config = AmritaConfig()
    config.response.include_raw_response = True
    preset = ModelPreset(protocol="openai-responses", provider="example")
    adapter = OpenAIResponsesAdapter(preset, config)
    raw = _raw()
    client = NS(responses=NS(create=AsyncMock(return_value=raw)))
    with patch.object(adapter, "_client", return_value=client):
        response = await adapter.call_tools([], [])
        assert response.raw_response is raw
        assert response.metrics.client_latency_ms is not None
        assert response.metadata.provider == "example"

    closed = []

    async def events(*args, **kwargs):
        try:
            yield "delta"
        finally:
            closed.append(True)

    with patch.object(adapter, "_generate", events):
        stream = adapter.call_api([])
        assert await anext(stream) == "delta"
        assert current_collector() is None
        await stream.aclose()
        assert closed == [True]
