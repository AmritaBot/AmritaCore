"""Structured MCP server specification and input types.

Kept separate from ``_parser.py`` so callers can import ``MCPServerSpec``
without pulling ``fastmcp`` at module import time.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from typing_extensions import Self

if TYPE_CHECKING:
    from fastmcp.client.transports import ClientTransport

MCPTransportType = Literal["streamable", "sse", "stdio", "auto"]

_USERINFO_RE = re.compile(r"(://)([^/@]+)@")


def sanitize_mcp_target(target: object) -> str:
    """Return a log-safe label for an MCP target, stripping URL credentials."""
    if isinstance(target, MCPServerSpec):
        return target.identifier
    if isinstance(target, Path):
        return str(target)
    if isinstance(target, str):
        return _USERINFO_RE.sub(r"\1***@", target.strip())
    return type(target).__name__


class MCPServerSpec(BaseModel):
    """Structured configuration for a single MCP server connection.

    Prefer this over cramming tokens or headers into URL strings: credentials
    stay out of URLs and logs, and callers can inject custom ``httpx``
    factories or ``Auth`` objects directly.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str | None = Field(
        default=None,
        description="Logical identifier used as lookup key and in logs.",
    )
    transport: MCPTransportType = Field(
        default="auto",
        description="Transport mode: 'streamable', 'sse', 'stdio', or 'auto'.",
    )
    url: str | None = Field(
        default=None,
        description="Endpoint URL for HTTP/SSE transports.",
    )
    command: str | None = Field(
        default=None,
        description="Executable command for stdio transport.",
    )
    args: list[str] = Field(
        default_factory=list,
        description="Command arguments for stdio transport.",
    )
    env: dict[str, str] | None = Field(
        default=None,
        description="Optional environment variables for stdio subprocess.",
    )
    cwd: str | None = Field(
        default=None,
        description="Optional working directory for stdio subprocess.",
    )
    auth: SecretStr | str | tuple[str, str] | Any | None = Field(
        default=None,
        description=(
            "Authentication: SecretStr/str for Bearer token (or 'oauth'), "
            "(username, password) tuple for Basic Auth, or a fastmcp/httpx Auth object."
        ),
    )
    headers: dict[str, str] | None = Field(
        default=None,
        description="Additional static HTTP headers for HTTP/SSE transports.",
    )
    httpx_client_factory: Callable[..., Any] | None = Field(
        default=None,
        description="Optional factory passed to fastmcp HTTP/SSE transports for shared pooling.",
    )
    verify: Any = Field(
        default=None,
        description="Optional SSL verification setting passed to HTTP/SSE transports.",
    )
    connection_ttl: int = Field(
        default=60,
        ge=-1,
        description="Idle connection TTL in seconds (-1 keeps connection resident).",
    )
    timeout: float | None = Field(
        default=None,
        gt=0,
        description="Optional per-request timeout in seconds passed to fastmcp.Client.",
    )

    @model_validator(mode="after")
    def _validate_target(self) -> Self:
        if self.transport == "stdio":
            if not self.command:
                raise ValueError("stdio transport requires a non-empty 'command'")
        elif self.transport in ("streamable", "sse"):
            if not self.url:
                raise ValueError(
                    f"{self.transport} transport requires a non-empty 'url'"
                )
        else:
            has_url = bool(self.url)
            has_cmd = bool(self.command)
            if has_url == has_cmd:
                raise ValueError(
                    "auto transport requires exactly one of 'url' or 'command'"
                )
        return self

    @property
    def identifier(self) -> str:
        """Stable, credential-free identifier for indexing and logging."""
        if self.name:
            return self.name
        if self.url:
            return _USERINFO_RE.sub(r"\1***@", self.url.strip())
        return f"stdio:{self.command}"


if TYPE_CHECKING:
    MCPServerInput: TypeAlias = str | Path | MCPServerSpec | ClientTransport
else:
    MCPServerInput = Any
