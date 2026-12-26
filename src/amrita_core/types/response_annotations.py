from __future__ import annotations

from typing import Any

from pydantic import Field

from amrita_core.types.base import BaseModel


class Annotation(BaseModel):
    """A span in the owning text block, using half-open character offsets."""

    type: str
    start_index: int | None = None
    end_index: int | None = None
    text: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Citation(Annotation):
    title: str | None = None
    url: str | None = None
    file_id: str | None = None
    document_index: int | None = None


class TokenProbability(BaseModel):
    token: str
    logprob: float
    bytes: list[int] | None = None


class TokenLogprob(TokenProbability):
    top_logprobs: list[TokenProbability] | None = None


class ResponseLogProbs(BaseModel):
    content: list[TokenLogprob] | None = None
    refusal: list[TokenLogprob] | None = None
    average_logprob: float | None = None
