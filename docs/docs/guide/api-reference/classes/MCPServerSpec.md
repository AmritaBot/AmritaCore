# MCPServerSpec

`MCPServerSpec` is a structured Pydantic configuration model for a single MCP server connection.

## Overview

Prefer `MCPServerSpec` over packing credentials or headers into URL strings: secrets stay out of URLs and logs, and callers can pass custom `httpx` client factories or `Auth` objects directly. Importing `MCPServerSpec` does not import `fastmcp` at module load time.

`MCPServerInput` is the type alias accepted by `MCPClient` and `MultiClientManager`: `str | Path | MCPServerSpec | ClientTransport`.

## Properties

- `name` (`str | None`): Logical identifier used as lookup key and in logs. Default `None`
- `transport` (`Literal["streamable", "sse", "stdio", "auto"]`): Transport mode. Default `"auto"`
- `url` (`str | None`): Endpoint URL for HTTP/SSE transports. Required when `transport` is `"streamable"` or `"sse"`
- `command` (`str | None`): Executable command for stdio transport. Required when `transport` is `"stdio"`
- `args` (`list[str]`): Command arguments for stdio transport. Default `[]`
- `env` (`dict[str, str] | None`): Optional environment variables for stdio subprocess
- `cwd` (`str | None`): Optional working directory for stdio subprocess
- `auth` (`SecretStr | str | tuple[str, str] | Any | None`): Authentication — `SecretStr`/`str` for Bearer token (or `"oauth"`), `(username, password)` for Basic Auth, or a `fastmcp`/`httpx` Auth object
- `headers` (`dict[str, str] | None`): Additional static HTTP headers for HTTP/SSE transports
- `httpx_client_factory` (`Callable[..., Any] | None`): Optional factory passed to `fastmcp` HTTP/SSE transports for shared connection pooling
- `verify` (`Any`): Optional SSL verification setting passed to HTTP/SSE transports
- `connection_ttl` (`int`): Idle connection TTL in seconds (`>= -1`; `-1` keeps connection resident). Default `60`
- `timeout` (`float | None`): Optional per-request timeout in seconds (`> 0`) passed to `fastmcp.Client`
- `identifier` (`str`, read-only property): Stable, credential-free identifier for indexing and logging

## Validation Rules

- `transport="stdio"` requires a non-empty `command`.
- `transport="streamable"` or `"sse"` requires a non-empty `url`.
- `transport="auto"` requires **exactly one** of `url` or `command`.

## Example

```python
from pydantic import SecretStr
from amrita_core import MCPServerSpec, MultiClientManager

spec = MCPServerSpec(
    name="docs-mcp",
    transport="streamable",
    url="https://mcp.example.com/mcp",
    auth=SecretStr("tok_secret"),
    headers={"X-Tenant": "acme"},
    connection_ttl=120,
    timeout=30.0,
)

async with MultiClientManager() as manager:
    await manager.register(spec)
```

## Related Documentation

- [`MCPClient`](MCPClient.md) — Single MCP server client
- [`MultiClientManager`](MultiClientManager.md) — Isolated multi-client MCP manager
- [MCP Servers](../../extensions-integration/mcp-server.md) — End-to-end integration guide
