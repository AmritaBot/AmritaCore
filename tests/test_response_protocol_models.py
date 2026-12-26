"""Portable response contract independent of adapter SDKs."""

import pytest
from pydantic import ValidationError

import amrita_core
from amrita_core import types
from amrita_core.types import response as r


def test_public_exports_and_legacy_shape():
    for name in r.__all__:
        assert getattr(amrita_core, name) is getattr(types, name) is getattr(r, name)
    response = r.UniResponse[str, None](content="hello", tool_calls=None)
    assert set(response.model_dump()) == {"role", "content", "usage", "metadata"}
    assert response.metrics.tokens_per_second is None
    assert not response.has_images
    assert not response.has_tool_calls
    assert not response.is_incomplete
    assert not response.is_refusal
    response.metrics.tokens_per_second = 0
    assert response.model_dump()["metrics"]["tokens_per_second"] == 0


def test_ordered_items_and_client_only_tool_projection():
    data = {
        "output_items": [
            {
                "type": "text",
                "text": "before",
                "citations": [{"type": "url", "url": "https://example.com"}],
            },
            {"type": "image", "url": "https://example.com/image"},
            {"type": "text", "text": "after", "annotations": [{"type": "custom"}]},
            {"type": "reasoning", "text": "one", "signature": "a"},
            {"type": "reasoning", "summary": "two", "signature": "b"},
            {"type": "reasoning", "redacted": True, "encrypted_content": "secret"},
            {"type": "server_tool_call", "call_id": "s", "name": "search"},
            {"type": "server_tool_result", "call_id": "s", "result": "ok"},
            {
                "type": "tool_call",
                "tool_call": {
                    "id": "c",
                    "function": {"name": "run", "arguments": "{}"},
                },
            },
        ]
    }
    response = r.UniResponse.model_validate(data)
    assert response.content == "beforeafter"
    assert response.images[0].url == "https://example.com/image"
    assert response.output_items
    assert response.output_items[1] is response.images[0]
    assert response.citations
    assert response.citations[0].type == "url"
    assert response.annotations
    assert response.annotations[0].type == "custom"
    assert response.reasoning_content == "onetwo"
    assert [
        i.signature for i in response.output_items if isinstance(i, r.ReasoningOutput)
    ] == ["a", "b", None]
    assert response.tool_calls
    assert [c.id for c in response.tool_calls] == ["c"]
    assert "content" not in data
    assert "secret" not in str(response)


def test_explicit_shortcuts_win_even_when_empty():
    response = r.UniResponse(
        content="",
        tool_calls=[],
        reasoning_content="",
        output_items=[
            r.TextOutput(text="not projected"),
            r.ReasoningOutput(text="summary"),
            r.RefusalOutput(text="declined"),
        ],
    )
    assert response.content == response.reasoning_content == ""
    assert response.tool_calls == []
    assert response.is_refusal
    assert response.refusal == "declined"


def test_media_and_raw_response_kept_out_of_dumps():
    raw = object()
    response = r.UniResponse(
        content=None,
        tool_calls=None,
        raw_response=raw,
        reasoning_signature='{"items": [{"encrypted_content":"opaque"}]}',
        output_items=[
            r.ImageOutput(data="secret"),
            r.ImageOutput(url="data:image/png;base64,secret"),
            r.AudioOutput(data="secret"),
            r.FileOutput(data="secret"),
            r.UnknownOutput(original_type="future", data={"bytes": "secret"}),
        ],
    )
    assert response.content is None
    assert response.tool_calls is None
    assert response.raw_response is raw
    assert response.has_images
    assert response.has_audio
    assert response.has_files
    assert (
        response.images[0].data
        == response.audios[0].data
        == response.files[0].data
        == "secret"
    )
    assert "raw_response" not in response.model_dump()
    assert "secret" not in response.model_dump_json()
    assert "secret" not in repr(response)
    assert "opaque" not in repr(response)
    assert response.model_dump()["reasoning_signature"] == response.reasoning_signature
    with pytest.raises(ValidationError, match="media output requires"):
        r.ImageOutput()


def test_metadata_usage_and_extension_round_trip():
    data = {
        "content": None,
        "tool_calls": None,
        "output_items": [],
        "metadata": {
            "response_id": "resp",
            "original_request_id": "req",
            "status": "incomplete",
            "stop_reason": "content_filter",
            "raw_stop_reason": "SAFETY",
        },
        "usage": {
            "prompt_tokens": 1,
            "completion_tokens": 2,
            "total_tokens": 3,
            "reasoning_tokens": 0,
        },
        "safety": {"blocked": True, "ratings": [{"category": "custom"}]},
        "metrics": {"tokens_per_second": 10, "tokens_per_second_source": "provider"},
        "logprobs": {"content": [{"token": "a", "logprob": -0.5}]},
    }
    response = r.UniResponse.model_validate(data)
    assert response.is_incomplete
    assert not response.is_refusal
    assert response.usage
    assert response.usage.reasoning_tokens == 0
    assert response.usage.cache_miss is None
    assert r.UniResponse.model_validate_json(response.model_dump_json()) == response
