"""Shared adapter helpers for provider timings and opt-in raw snapshots."""

from __future__ import annotations

import inspect
import math
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing
from functools import wraps
from typing import Any, TypeVar

from amrita_core.metrics import (
    ResponseMetricsCollector,
    current_collector,
    derive_rates,
)
from amrita_core.types.response import UniResponse

_Response = TypeVar("_Response", bound=UniResponse)

# Keys with units other than milliseconds are converted on ingestion.
_FIELDS = {
    "tokens_per_second": ("tokens_per_second", 1),
    "output_tokens_per_second": ("tokens_per_second", 1),
    "predicted_per_second": ("tokens_per_second", 1),
    "prompt_tokens_per_second": ("prompt_tokens_per_second", 1),
    "prompt_per_second": ("prompt_tokens_per_second", 1),
    "ttft_ms": ("ttft_ms", 1),
    "time_to_first_token_ms": ("ttft_ms", 1),
    "queue_time_ms": ("queue_time_ms", 1),
    "prompt_time_ms": ("prompt_time_ms", 1),
    "completion_time_ms": ("completion_time_ms", 1),
    "total_time_ms": ("total_time_ms", 1),
    # llama.cpp
    "predicted_ms": ("completion_time_ms", 1),
    "prompt_ms": ("prompt_time_ms", 1),
    "predicted_n": ("completion_count", 1),
    "prompt_n": ("prompt_count", 1),
    "predicted_per_token_ms": ("details.predicted_per_token_ms", 1),
    "prompt_per_token_ms": ("details.prompt_per_token_ms", 1),
    # Ollama reports durations in nanoseconds.
    "load_duration": ("details.load_time_ms", 1e-6),
    "eval_duration": ("completion_time_ms", 1e-6),
    "prompt_eval_duration": ("prompt_time_ms", 1e-6),
    "total_duration": ("total_time_ms", 1e-6),
    "eval_count": ("completion_count", 1),
    "prompt_eval_count": ("prompt_count", 1),
    # Groq reports timings in seconds.
    "queue_time": ("queue_time_ms", 1000),
    "prompt_time": ("prompt_time_ms", 1000),
    "completion_time": ("completion_time_ms", 1000),
    "total_time": ("total_time_ms", 1000),
}


def _read_fields(obj: Any, timings: dict[str, float]) -> None:
    if obj is None:
        return
    if isinstance(obj, Mapping):
        fields = obj
    else:
        fields = getattr(obj, "__dict__", {})
        # OpenAI-compatible providers return untyped fields as SDK extras.
        extras = getattr(obj, "model_extra", None)
        if isinstance(extras, Mapping):
            _read_fields(extras, timings)
    for key, value in fields.items():
        spec = _FIELDS.get(key)
        if (
            spec is None
            or isinstance(value, bool)
            or not isinstance(value, (int, float, str))
        ):
            continue
        name, scale = spec
        try:
            number = float(value) * scale
        except (ValueError, OverflowError):
            continue
        if math.isfinite(number) and number >= 0:
            timings[name] = number


def _extract(raw: Any, timings: dict[str, float]) -> None:
    """Only retain allowlisted numeric data, never a stream event history."""
    _read_fields(raw, timings)
    for key in ("usage", "timings", "metrics", "x_groq"):
        obj = raw.get(key) if isinstance(raw, Mapping) else getattr(raw, key, None)
        if obj is not None:
            _read_fields(obj, timings)
            if key == "x_groq":
                usage = (
                    obj.get("usage")
                    if isinstance(obj, Mapping)
                    else getattr(obj, "usage", None)
                )
                _read_fields(usage, timings)


def collect_response(func: Callable[..., Any]) -> Callable[..., Any]:
    """Apply the same response settings for callers bypassing the gateway.

    Gateway calls already own the active collector, including their fallback
    bookkeeping. Never bind that context across a yield to application code.
    """

    def direct(adapter: Any) -> ResponseMetricsCollector | None:
        if current_collector() is not None:
            return None
        settings = adapter.config.response
        return ResponseMetricsCollector(
            settings.collect_metrics, settings.include_raw_response
        )

    if inspect.isasyncgenfunction(func):

        @wraps(func)
        async def stream(
            adapter: Any, *args: Any, **kwargs: Any
        ) -> AsyncGenerator[Any, None]:
            collector = direct(adapter)
            async with aclosing(func(adapter, *args, **kwargs)) as source:
                if collector is None:
                    async for value in source:
                        yield value
                    return
                while True:
                    with collector:
                        try:
                            value = await anext(source)
                        except StopAsyncIteration:
                            return
                    if isinstance(value, UniResponse):
                        collector.finalize(value)
                    yield value

        return stream

    @wraps(func)
    async def call(adapter: Any, *args: Any, **kwargs: Any) -> UniResponse:
        collector = direct(adapter)
        if collector is None:
            return await func(adapter, *args, **kwargs)
        with collector:
            response = await func(adapter, *args, **kwargs)
        collector.finalize(response)
        return response

    return call


def observe(chunk: Any) -> None:
    """Capture provider timings even if sent before the final usage chunk."""
    collector = current_collector()
    if collector is not None and collector.enabled:
        _extract(chunk, collector.provider_timings)


def enrich(response: _Response, raw: Any, *, stream: bool) -> _Response:
    """Apply native metrics even for direct calls outside the Core gateway."""
    collector = current_collector()
    if collector is not None:
        if collector.include_raw_response:
            response.raw_response = raw
        if not collector.enabled:
            return response

    metrics = response.metrics
    metrics.is_stream = stream
    timings = collector.provider_timings.copy() if collector is not None else {}
    _extract(raw, timings)
    usage = response.usage
    prompt = timings.pop("prompt_count", usage.prompt_tokens if usage else None)
    completion = timings.pop(
        "completion_count", usage.completion_tokens if usage else None
    )
    for name, value in timings.items():
        if name.startswith("details."):
            metrics.details[name.removeprefix("details.")] = value
        else:
            setattr(metrics, name, value)
    if "tokens_per_second" in timings:
        metrics.tokens_per_second_source = "provider"
    if "prompt_tokens_per_second" in timings:
        metrics.prompt_tokens_per_second_source = "provider"
    if "ttft_ms" in timings:
        metrics.ttft_source = "provider"
    derive_rates(metrics, prompt, completion)
    return response
