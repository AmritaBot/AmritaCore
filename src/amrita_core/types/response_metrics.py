from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from amrita_core.types.base import BaseModel

MetricSource = Literal["provider", "provider_derived", "client", "estimated"]


class ResponseMetrics(BaseModel):
    """Timings (milliseconds) and throughput (tokens/second) for one attempt.

    Missing values mean unobserved, not zero. Server timings and end-to-end
    client observations are kept separate even when a provider supplies TPS.
    """

    latency_ms: float | None = None
    ttft_ms: float | None = None
    tokens_per_second: float | None = None
    prompt_tokens_per_second: float | None = None
    effective_tokens_per_second: float | None = None
    """End-to-end throughput, including prefill and network latency."""

    queue_time_ms: float | None = None
    prompt_time_ms: float | None = None
    completion_time_ms: float | None = None
    total_time_ms: float | None = None

    client_latency_ms: float | None = None
    client_ttft_ms: float | None = None
    client_tokens_per_second: float | None = None

    is_stream: bool | None = None
    retry_count: int = 0
    fallback_count: int = 0

    tokens_per_second_source: MetricSource | None = None
    prompt_tokens_per_second_source: MetricSource | None = None
    ttft_source: MetricSource | None = None
    details: dict[str, Any] = Field(default_factory=dict)
