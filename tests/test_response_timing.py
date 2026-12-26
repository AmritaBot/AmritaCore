"""Provider timing normalization and gateway collector boundary tests."""

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import BaseModel, ConfigDict

from amrita_core import metrics
from amrita_core.adapters._response import enrich, observe
from amrita_core.metrics import ResponseMetricsCollector, current_collector, mark_output
from amrita_core.types.response import UniResponse, UniResponseUsage


def _response() -> UniResponse:
    return UniResponse(
        content="ok",
        tool_calls=None,
        usage=UniResponseUsage(
            prompt_tokens=100, completion_tokens=51, total_tokens=151
        ),
    )


def test_native_rate_wins_across_stream_events(monkeypatch):
    class Event(BaseModel):
        model_config = ConfigDict(extra="allow")

    now = 0
    monkeypatch.setattr(metrics.time, "perf_counter_ns", lambda: now * 1_000_000)
    collector = ResponseMetricsCollector(include_raw_response=True)
    raw = {"usage": {"completion_time": 2}}
    with collector:
        observe(
            Event.model_validate(
                {
                    "timings": {
                        "predicted_per_second": 128.75,
                        "prompt_per_second": 233,
                        "ttft_ms": 20,
                    }
                }
            )
        )
        now = 50
        mark_output()
        now = 550
        mark_output()
        response = enrich(_response(), raw, stream=True)
    result = collector.finalize(response)
    assert response.raw_response is raw
    assert "raw_response" not in response.model_dump()
    assert result.tokens_per_second == 128.75
    assert result.tokens_per_second_source == "provider"
    assert result.prompt_tokens_per_second == 233
    assert result.prompt_tokens_per_second_source == "provider"
    assert result.ttft_ms == 20
    assert result.ttft_source == "provider"
    assert result.client_ttft_ms == 50
    assert result.client_tokens_per_second == 100
    assert result.completion_time_ms == 2000


def test_nonstreaming_does_not_invent_ttft_or_generation_rate(monkeypatch):
    now = 0
    monkeypatch.setattr(metrics.time, "perf_counter_ns", lambda: now)
    with ResponseMetricsCollector() as collector:
        now = 2_000_000_000
        collector.mark_chunk("whole message")
        response = enrich(_response(), {}, stream=False)
    result = collector.finalize(response)
    assert result.effective_tokens_per_second == 25.5
    assert result.tokens_per_second is None
    assert result.ttft_ms is None
    assert result.client_ttft_ms is None
    assert response.raw_response is None


def test_pause_and_third_party_fallback(monkeypatch):
    now = 0
    monkeypatch.setattr(metrics.time, "perf_counter_ns", lambda: now * 1_000_000)
    collector = ResponseMetricsCollector()
    with collector:
        collector.mark_chunk("")
        collector.mark_chunk({"role": "assistant"})
        now = 40
        collector.mark_chunk("first")
    assert current_collector() is None
    now += 8000
    mark_output()
    with collector:
        now += 250
        mark_output()
        now += 10
        collector.mark_chunk("second")
    with collector:
        now += 100
        collector.mark_chunk(_response())
    result = collector.finalize(_response())
    assert result.latency_ms == result.client_latency_ms == 400
    assert result.ttft_ms == 40
    assert result.ttft_source == "client"
    assert result.tokens_per_second == 200
    assert result.tokens_per_second_source == "estimated"


def test_ollama_durations_and_counts():
    raw = SimpleNamespace(
        eval_count=500,
        load_duration=40_000_000,
        eval_duration=2_500_000_000,
        prompt_eval_duration=500_000_000,
        prompt_eval_count=200,
        total_duration=3_000_000_000,
    )
    result = enrich(_response(), raw, stream=False).metrics
    assert result.completion_time_ms == 2500
    assert result.details == {"load_time_ms": 40}
    assert result.tokens_per_second == 200
    assert result.tokens_per_second_source == "provider_derived"
    assert result.prompt_tokens_per_second == 400
    assert result.total_time_ms == 3000


def test_groq_durations_from_final_usage():
    raw = {
        "x_groq": {
            "usage": {
                "prompt_time": 0.5,
                "completion_time": 1.5,
                "queue_time": 0.125,
                "total_time": 2.125,
            }
        }
    }
    result = enrich(_response(), raw, stream=True).metrics
    assert result.tokens_per_second == 34
    assert result.prompt_tokens_per_second == 200
    assert result.total_time_ms == 2125
    assert result.queue_time_ms == 125


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -2, True, "bad", None])
def test_invalid_and_zero_duration_do_not_break_response(value):
    raw = {
        "metrics": {"tokens_per_second": value, "completion_time_ms": 0, "ttft_ms": 0}
    }
    with ResponseMetricsCollector() as collector:
        mark_output()
        response = enrich(_response(), raw, stream=True)
    result = collector.finalize(response)
    assert result.ttft_ms == 0
    assert result.tokens_per_second is None


def test_disabled_measurements_keep_raw_and_reset_on_exception():
    raw = {"tokens_per_second": 8}

    def interrupted():
        with ResponseMetricsCollector(
            enabled=False, include_raw_response=True
        ) as inner:
            mark_output()
            observe(raw)
            response = enrich(_response(), raw, stream=True)
            assert inner.finalize(response).tokens_per_second is None
            assert response.raw_response is raw
            raise ValueError("interrupted")

    with ResponseMetricsCollector() as outer:
        with pytest.raises(ValueError, match="interrupted"):
            interrupted()
        assert current_collector() is outer
        assert outer.finalize(_response()).ttft_ms is None
    assert current_collector() is None


@pytest.mark.asyncio
async def test_attempts_do_not_share_metrics():
    async def collect(value):
        with ResponseMetricsCollector() as collector:
            observe({"tokens_per_second": value})
            await asyncio.sleep(0)
            assert current_collector() is collector
            return enrich(_response(), None, stream=True).metrics.tokens_per_second

    assert await asyncio.gather(collect(1), collect(2)) == [1, 2]
    assert current_collector() is None
