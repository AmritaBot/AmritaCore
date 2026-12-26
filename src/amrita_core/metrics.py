"""Attempt-scoped response timing. Never keep a collector bound across a yield."""

from __future__ import annotations

import math
import time
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from typing_extensions import Self

from amrita_core.types.response_metrics import ResponseMetrics

if TYPE_CHECKING:
    from amrita_core.types.response import UniResponse

_active: ContextVar[ResponseMetricsCollector | None] = ContextVar(
    "response_collector", default=None
)


def current_collector() -> ResponseMetricsCollector | None:
    return _active.get()


def mark_output() -> None:
    """Signal a nonempty generated delta at the adapter read boundary."""
    collector = current_collector()
    if collector is not None:
        collector.mark_output()


def _rate(tokens: float | None, duration_ms: float | None) -> float | None:
    if tokens is None or tokens < 0 or not duration_ms or duration_ms <= 0:
        return None
    value = tokens / duration_ms * 1000
    return value if math.isfinite(value) else None


def derive_rates(
    metrics: ResponseMetrics,
    prompt_tokens: float | None,
    completion_tokens: float | None,
) -> None:
    """Use provider durations only when no explicit throughput was reported."""
    if metrics.tokens_per_second is None:
        rate = _rate(completion_tokens, metrics.completion_time_ms)
        if rate is not None:
            metrics.tokens_per_second = rate
            metrics.tokens_per_second_source = "provider_derived"
    if metrics.prompt_tokens_per_second is None:
        rate = _rate(prompt_tokens, metrics.prompt_time_ms)
        if rate is not None:
            metrics.prompt_tokens_per_second = rate
            metrics.prompt_tokens_per_second_source = "provider_derived"


class ResponseMetricsCollector:
    """One collector per request attempt, re-entered for each adapter anext().

    Only time inside the context counts. Between scopes the consumer may be
    suspended or even running another model request. No SDK objects are kept.
    """

    def __init__(self, enabled: bool = True, include_raw_response: bool = False):
        self.enabled = enabled
        self.include_raw_response = include_raw_response
        self.provider_timings: dict[str, float] = {}
        self._token: Token[ResponseMetricsCollector | None] | None = None
        self._elapsed_ns = 0
        self._started_ns: int | None = None
        self._first_ns: int | None = None
        self._last_ns: int | None = None
        self._marked = False

    def __enter__(self) -> Self:
        if self._token is not None:
            raise RuntimeError("A collector cannot time concurrent attempts")
        self._marked = False
        self.start()
        self._token = _active.set(self)
        return self

    def __exit__(self, *exc: object) -> None:
        assert self._token is not None
        _active.reset(self._token)
        self._token = None
        self.finish()

    def start(self) -> None:
        if self.enabled and self._started_ns is None:
            self._started_ns = time.perf_counter_ns()

    def _elapsed(self) -> int:
        if self._started_ns is None:
            return self._elapsed_ns
        return self._elapsed_ns + time.perf_counter_ns() - self._started_ns

    def finish(self) -> None:
        self._elapsed_ns = self._elapsed()
        self._started_ns = None

    def mark_output(self) -> None:
        if not self.enabled:
            return
        self._marked = True
        self._last_ns = self._elapsed()
        if self._first_ns is None:
            self._first_ns = self._last_ns

    def mark_chunk(self, chunk: object) -> None:
        """Third-party text stream fallback; prefer an adapter timestamp."""
        if not self._marked and isinstance(chunk, str) and chunk:
            self.mark_output()

    def finalize(self, response: UniResponse) -> ResponseMetrics:
        metrics = response.metrics
        if not self.enabled:
            return metrics
        elapsed_ms = self._elapsed() / 1_000_000
        metrics.latency_ms = metrics.client_latency_ms = elapsed_ms
        usage = response.usage
        if usage is not None:
            derive_rates(metrics, usage.prompt_tokens, usage.completion_tokens)
            metrics.effective_tokens_per_second = _rate(
                usage.completion_tokens, elapsed_ms
            )

        if (
            metrics.is_stream is False
            or self._first_ns is None
            or self._last_ns is None
        ):
            return metrics

        metrics.client_ttft_ms = self._first_ns / 1_000_000
        if metrics.ttft_ms is None:
            metrics.ttft_ms = metrics.client_ttft_ms
            metrics.ttft_source = "client"

        # A delta may contain multiple tokens. Exclude one initial token and
        # label the client rate as an estimate, never a provider measurement.
        count = usage.completion_tokens if usage is not None else None
        if count and count > 1:
            duration_ms = (self._last_ns - self._first_ns) / 1_000_000
            rate = _rate(count - 1, duration_ms)
            metrics.client_tokens_per_second = rate
            if metrics.tokens_per_second is None and rate is not None:
                metrics.tokens_per_second = rate
                metrics.tokens_per_second_source = "estimated"
        return metrics
