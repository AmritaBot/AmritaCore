from __future__ import annotations

from typing import Any

from pydantic import Field

from amrita_core.types.base import BaseModel


class SafetyRating(BaseModel):
    category: str
    probability: str | float | None = None
    severity: str | float | None = None
    blocked: bool | None = None


class ResponseSafety(BaseModel):
    blocked: bool | None = None
    block_reason: str | None = None
    ratings: list[SafetyRating] | None = None
    prompt_feedback: dict[str, Any] | None = None
    content_filter_results: dict[str, Any] | None = None
    details: dict[str, Any] = Field(default_factory=dict)
