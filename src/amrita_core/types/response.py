from __future__ import annotations

import typing
from datetime import datetime
from typing import Any, Generic, Literal
from uuid import uuid4

from pydantic import ConfigDict, Field, TypeAdapter, model_validator

from amrita_core.types.base import BaseModel
from amrita_core.types.response_annotations import (
    Annotation,
    Citation,
    ResponseLogProbs,
    TokenLogprob,
    TokenProbability,
)
from amrita_core.types.response_items import (
    AudioOutput,
    BaseOutputItem,
    FileOutput,
    ImageOutput,
    ReasoningOutput,
    RefusalOutput,
    ResponseItem,
    ServerToolCallOutput,
    ServerToolResultOutput,
    TextOutput,
    ToolCallOutput,
    UnknownOutput,
)
from amrita_core.types.response_metrics import (
    MetricSource,
    ResponseMetrics,
)
from amrita_core.types.response_safety import (
    ResponseSafety,
    SafetyRating,
)
from amrita_core.types.tool import ToolCall

T = typing.TypeVar("T")
T_INT = typing.TypeVar("T_INT", int, None, int | None)
T_TOOL = typing.TypeVar("T_TOOL", list[ToolCall], None, list[ToolCall] | None)
STOP_REASON = Literal[
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "pause_turn",
    "refusal",
    "content_filter",
    "context_length",
    "malformed_tool_call",
    "resource_exhausted",
    "other",
]
ResponseStatus = Literal[
    "completed", "incomplete", "in_progress", "queued", "cancelled", "failed", "other"
]
_OUTPUT_ITEMS = TypeAdapter(list[ResponseItem])


class UniResponseUsage(BaseModel, Generic[T_INT]):
    prompt_tokens: T_INT
    """The number of prompt tokens which were used."""
    completion_tokens: T_INT
    """The number of completion tokens which were used."""
    total_tokens: T_INT
    """The total number of tokens which were used."""
    cache_creation: int | None = None
    """The number of tokens used to create the cache entry."""
    cache_hit: int | None = None
    """The number of tokens read from the cache."""

    # Breakdowns of the provider totals, not additional billable tokens.
    cache_miss: int | None = Field(default=None, exclude_if=lambda v: v is None)
    cache_creation_5m: int | None = Field(default=None, exclude_if=lambda v: v is None)
    cache_creation_1h: int | None = Field(default=None, exclude_if=lambda v: v is None)
    reasoning_tokens: int | None = Field(default=None, exclude_if=lambda v: v is None)
    audio_input_tokens: int | None = Field(default=None, exclude_if=lambda v: v is None)
    audio_output_tokens: int | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    image_input_tokens: int | None = Field(default=None, exclude_if=lambda v: v is None)
    image_output_tokens: int | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    accepted_prediction_tokens: int | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    rejected_prediction_tokens: int | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    server_tool_usage: dict[str, int] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    details: dict[str, Any] = Field(default_factory=dict, exclude_if=lambda v: not v)

    model_config = ConfigDict(extra="allow")


class RequestMetadata(BaseModel):
    request_id: str = Field(
        default_factory=lambda: str(uuid4()),
        description="Unique request ID",
    )
    original_request_id: str | None = Field(
        default=None,
        description="Original request ID from Adapter",
    )
    model: str = Field(default="__NOT_GIVEN__", description="LLM Used for request")
    stop_sequence: str | None = Field(
        default=None,
        description="Stop sequence",
    )
    stop_reason: STOP_REASON | None = Field(
        default=None,
        description="Stop reason",
    )
    response_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    previous_response_id: str | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    provider: str | None = Field(default=None, exclude_if=lambda v: v is None)
    adapter: str | None = Field(default=None, exclude_if=lambda v: v is None)
    preset_name: str | None = Field(default=None, exclude_if=lambda v: v is None)
    requested_model: str | None = Field(default=None, exclude_if=lambda v: v is None)
    model_version: str | None = Field(default=None, exclude_if=lambda v: v is None)
    system_fingerprint: str | None = Field(default=None, exclude_if=lambda v: v is None)
    service_tier: str | None = Field(default=None, exclude_if=lambda v: v is None)
    raw_stop_reason: str | None = Field(default=None, exclude_if=lambda v: v is None)
    created_at: datetime | None = Field(default=None, exclude_if=lambda v: v is None)
    completed_at: datetime | None = Field(default=None, exclude_if=lambda v: v is None)
    status: ResponseStatus | None = Field(default=None, exclude_if=lambda v: v is None)
    incomplete_details: dict[str, Any] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    provider_metadata: dict[str, Any] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )

    model_config = ConfigDict(extra="allow")


class UniResponse(
    BaseModel,
    Generic[T, T_TOOL],
):
    """Unified response format"""

    model_config = ConfigDict(extra="allow")

    role: Literal["assistant"] = Field(
        default="assistant",  # Regardless of whether there's content/tool_call, role is assistant
        description="Role",
    )

    usage: UniResponseUsage | None = None
    content: T = Field(
        ...,
        description="Content",
        exclude_if=lambda x: x is None,
    )
    tool_calls: T_TOOL = Field(
        ...,
        description="Tool call results",
        exclude_if=lambda x: x is None,
    )
    reasoning_content: str | None = Field(
        default=None,
        description="Reasoning/thinking content from model",
        exclude_if=lambda x: x is None,
    )
    reasoning_signature: str | None = Field(
        default=None,
        description="Anthropic thinking signature (required for round-tripping)",
        exclude_if=lambda x: x is None,
    )
    metadata: RequestMetadata = Field(
        default_factory=RequestMetadata,
        description="Request metadata",
    )
    refusal: str | None = Field(default=None, exclude_if=lambda v: v is None)
    output_items: list[ResponseItem] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    citations: list[Citation] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    annotations: list[Annotation] | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    logprobs: ResponseLogProbs | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    safety: ResponseSafety | None = Field(default=None, exclude_if=lambda v: v is None)
    metrics: ResponseMetrics = Field(
        default_factory=ResponseMetrics, exclude_if=lambda m: not m.model_fields_set
    )
    raw_response: Any | None = Field(default=None, exclude=True, repr=False)

    def __str__(self) -> str:
        # Explicit model_dump() preserves replay data; logging must not.
        return self.model_dump_json(
            exclude={
                "reasoning_signature": True,
                "output_items": {"__all__": {"signature"}},
            }
        )

    @model_validator(mode="before")
    @classmethod
    def _project_items(cls, data: Any) -> Any:
        """Derive legacy views before generic validation, without mutating input."""
        if not isinstance(data, dict) or data.get("output_items") is None:
            return data
        items = _OUTPUT_ITEMS.validate_python(data["output_items"])
        values: dict[str, Any] = dict(data, output_items=items)
        if values.get("content") is None:
            values["content"] = (
                "".join(i.text for i in items if isinstance(i, TextOutput)) or None
            )
        if values.get("tool_calls") is None:
            values["tool_calls"] = [
                i.tool_call for i in items if isinstance(i, ToolCallOutput)
            ] or None
        if values.get("refusal") is None:
            values["refusal"] = (
                "".join(i.text for i in items if isinstance(i, RefusalOutput)) or None
            )
        if values.get("reasoning_content") is None:
            values["reasoning_content"] = (
                "".join(
                    i.text or i.summary or ""
                    for i in items
                    if isinstance(i, ReasoningOutput) and not i.redacted
                )
                or None
            )
        for key in ("citations", "annotations"):
            if values.get(key) is None:
                values[key] = [
                    entry
                    for i in items
                    if isinstance(i, TextOutput)
                    for entry in (getattr(i, key) or [])
                ] or None
        return values

    @property
    def images(self) -> list[ImageOutput]:
        return [i for i in self.output_items or () if isinstance(i, ImageOutput)]

    @property
    def has_images(self) -> bool:
        return bool(self.images)

    @property
    def audios(self) -> list[AudioOutput]:
        return [i for i in self.output_items or () if isinstance(i, AudioOutput)]

    @property
    def has_audio(self) -> bool:
        return bool(self.audios)

    @property
    def files(self) -> list[FileOutput]:
        return [i for i in self.output_items or () if isinstance(i, FileOutput)]

    @property
    def has_files(self) -> bool:
        return bool(self.files)

    @property
    def has_tool_calls(self) -> bool:
        return bool(self.tool_calls)

    @property
    def is_refusal(self) -> bool:
        return self.refusal is not None or self.metadata.stop_reason == "refusal"

    @property
    def is_incomplete(self) -> bool:
        return self.metadata.status == "incomplete" or self.metadata.stop_reason in (
            "max_tokens",
            "context_length",
        )


__all__ = [
    "STOP_REASON",
    "Annotation",
    "AudioOutput",
    "BaseOutputItem",
    "Citation",
    "FileOutput",
    "ImageOutput",
    "MetricSource",
    "ReasoningOutput",
    "RefusalOutput",
    "RequestMetadata",
    "ResponseItem",
    "ResponseLogProbs",
    "ResponseMetrics",
    "ResponseSafety",
    "ResponseStatus",
    "SafetyRating",
    "ServerToolCallOutput",
    "ServerToolResultOutput",
    "TextOutput",
    "TokenLogprob",
    "TokenProbability",
    "ToolCallOutput",
    "UniResponse",
    "UniResponseUsage",
    "UnknownOutput",
]
