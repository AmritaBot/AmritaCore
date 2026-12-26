from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator
from typing_extensions import Self

from amrita_core.types.base import BaseModel
from amrita_core.types.response_annotations import Annotation, Citation
from amrita_core.types.tool import ToolCall


class BaseOutputItem(BaseModel):
    id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class TextOutput(BaseOutputItem):
    type: Literal["text"] = "text"
    text: str
    citations: list[Citation] | None = None
    annotations: list[Annotation] | None = None


class _MediaOutput(BaseOutputItem):
    """Inline payloads are accessible in memory but omitted from dumps and logs."""

    mime_type: str | None = None
    data: str | None = Field(default=None, exclude=True, repr=False)
    url: str | None = Field(
        default=None, exclude_if=lambda v: bool(v and v.lower().startswith("data:"))
    )
    file_id: str | None = None

    @model_validator(mode="after")
    def _check_source(self) -> Self:
        if not (
            self.data
            or self.url
            or self.file_id
            or (isinstance(self, AudioOutput) and self.id)
        ):
            raise ValueError("media output requires data, url or file_id")
        return self


class ImageOutput(_MediaOutput):
    type: Literal["image"] = "image"
    width: int | None = None
    height: int | None = None
    revised_prompt: str | None = None


class AudioOutput(_MediaOutput):
    type: Literal["audio"] = "audio"
    transcript: str | None = None
    duration_ms: float | None = None
    expires_at: datetime | None = None


class FileOutput(_MediaOutput):
    type: Literal["file"] = "file"
    filename: str | None = None


class ReasoningOutput(BaseOutputItem):
    type: Literal["reasoning"] = "reasoning"
    text: str | None = None
    summary: str | None = None
    signature: str | None = None
    encrypted_content: str | None = Field(default=None, exclude=True, repr=False)
    redacted: bool = False


class ToolCallOutput(BaseOutputItem):
    type: Literal["tool_call"] = "tool_call"
    tool_call: ToolCall


class ServerToolCallOutput(BaseOutputItem):
    """Executed by the provider; never enqueue as a local tool call."""

    type: Literal["server_tool_call"] = "server_tool_call"
    call_id: str
    name: str
    arguments: dict[str, Any] | str | None = None
    status: str | None = None


class ServerToolResultOutput(BaseOutputItem):
    type: Literal["server_tool_result"] = "server_tool_result"
    call_id: str
    name: str | None = None
    result: Any = None
    status: str | None = None


class RefusalOutput(BaseOutputItem):
    type: Literal["refusal"] = "refusal"
    text: str


class UnknownOutput(BaseOutputItem):
    type: Literal["unknown"] = "unknown"
    original_type: str
    data: dict[str, Any] = Field(default_factory=dict, exclude=True, repr=False)


ResponseItem = Annotated[
    TextOutput
    | ImageOutput
    | AudioOutput
    | FileOutput
    | ReasoningOutput
    | ToolCallOutput
    | ServerToolCallOutput
    | ServerToolResultOutput
    | RefusalOutput
    | UnknownOutput,
    Field(discriminator="type"),
]
