# MCP Servers

AmritaCore embeds a **Model Context Protocol client** (`MCPClient` /
`MultiClientManager`) so any MCP server becomes a tool source.

## Server Configuration Formats

A server target (`MCPServerInput`) can be a structured [`MCPServerSpec`](../api-reference/classes/MCPServerSpec.md),
a `fastmcp` `ClientTransport`, or a legacy `str | Path` script.

Prefer `MCPServerSpec` in new code so credentials and headers stay out of URLs
and logs:

```python
from pydantic import SecretStr
from amrita_core import MCPServerSpec

spec = MCPServerSpec(
    name="docs-mcp",
    transport="streamable",
    url="https://mcp.example.com/mcp",
    auth=SecretStr("tok_secret"),
    headers={"X-Tenant": "acme"},
    connection_ttl=120,
    timeout=30.0,
)
```

Legacy string scripts remain supported. Remote servers use the **extra+transport**
syntax `EXTRA+PROTOCOL://[user:pwd@]host[:port]/path`, where `EXTRA` selects
the transport and `PROTOCOL` is `http` or `https`:

| Format                                  | Transport           | Notes                                                                 |
| --------------------------------------- | ------------------- | --------------------------------------------------------------------- |
| `streamable+http(s)://host[:port]/path` | Streamable HTTP     | The current MCP HTTP standard (recommended)                           |
| `sse+http(s)://host[:port]/path`        | HTTP + SSE (legacy) | `user:pwd@` becomes Basic Auth; a bare `user@` becomes a bearer token |
| `sse://host[:port]/path`                | HTTP + SSE          | Shorthand for `sse+http://...`                                        |
| `stdio://["cmd","arg1",...]`            | Local subprocess    | JSON array: first element is the command, the rest are arguments      |
| `"path/to/server.py"`                   | Local subprocess    | Plain file path (stdio)                                               |
| `http(s)://...`                         | Auto-detected       | Passed through to fastmcp, which detects the transport                |

Examples:

```python
"path/to/filesystem-server.py"  # stdio (file path)

'stdio://["uvx","mcp-server-git"]'  # stdio (command)
"streamable+http://mcp.example.com/mcp"  # Streamable HTTP
"sse+http://mcp.example.com/sse"  # HTTP + SSE (legacy)
"sse://mcp.example.com/sse"  # shorthand for sse+http
"sse+https://user:pwd@mcp.example.com/sse"  # SSE with Basic Auth
```

> **Note:** the transport keyword is `streamable`, not `stream`. A URL like
> `stream+http://...` is not a recognized extra and is passed through to
> fastmcp, which cannot parse it — use `streamable+http(s)://` instead.

## Standard Usage: `MCPServerSpec` & `MultiClientManager`

MCP clients are managed explicitly rather than auto-started from
`FunctionConfig`. Each `MultiClientManager` owns an isolated
`MultiToolsManager` by default and supports `async with` for clean shutdown.
Combine session MCP tools with global tools via
[`CompositeToolsManager`](../api-reference/classes/CompositeToolsManager.md):

```python
from pydantic import SecretStr
from amrita_core import (
    CompositeToolsManager,
    MCPServerSpec,
    MultiClientManager,
    ToolsManager,
)

async with MultiClientManager() as session_mcp:
    await session_mcp.register(
        MCPServerSpec(
            name="docs",
            transport="streamable",
            url="https://mcp.example.com/mcp",
            auth=SecretStr("tok_secret"),
        )
    )
    # Layer session-scoped MCP tools on top of global tools (read-only view).
    combined_tools = CompositeToolsManager(ToolsManager(), session_mcp.tools_manager)
```

Attach `session_mcp` and `combined_tools` to a session through its
`AbilityContext` (see [Data Backend](../concepts/data-backend.md)).

## Global Singleton: `ClientManager`

`ClientManager` is a **singleton** subclass of `MultiClientManager` that binds
to the global `ToolsManager()`:

```python
from amrita_core import ClientManager, MCPServerSpec

manager = ClientManager()  # singleton bound to global ToolsManager

# Register and connect immediately.
await manager.register(
    MCPServerSpec(
        name="local", transport="stdio", command="python", args=["path/to/server.py"]
    )
)

# Or in bulk (fails per-server without raising for the rest).
await manager.initialize_scripts_all(
    [
        "path/to/server-a.py",
        "sse+http://mcp.example.com/sse",
    ]
)

# Deferred: register first, connect later.
manager.register_only(server_script="path/to/server-b.py")
await manager.initialize_all()
```

`MultiClientManager` maps tool names to their client, remaps duplicate tool
names, and exposes `get_client_by_name(name)`,
`unregister_client(script, close=True)`, `reinitialize_all()`,
`update_tools(client)`, and `aclose()`.

## Direct `MCPClient` Usage

For a single server, use `MCPClient` directly — useful in tests or one-off
integrations:

```python
from amrita_core import MCPClient, MultiClientManager

client = MCPClient(
    "path/to/server.py",
    connection_ttl=120,  # TTL before idle close; -1 disables
    name="fs",
    timeout=30.0,
)

# Bind to a manager (registers + loads tools).
await client.bound_to(MultiClientManager())

# Or call a tool directly without going through the agent.
result = await client.simple_call("list_files", {"path": "/tmp"})
await client.aclose()
```

`connection_ttl` controls idle-close: after `ttl` seconds of no use the
connection is closed; the next call reconnects. `-1` keeps it open.

**Concurrency-safe by default.** Each server keeps one resident connection
that all tools share. `simple_call` runs the call inside `async with` on the
underlying fastmcp `Client` — a reentrant context manager with reference
counting — so parallel calls (e.g. the agent's tool runner) never tear the
connection down under each other. The connection is reclaimed only after the
last active call exits, then released by the TTL task.

## Multimodal Results

An MCP tool can return media, not just text. `simple_call` converts the server's
content blocks into the framework's types:

| MCP block           | Becomes                                          |
| ------------------- | ------------------------------------------------ |
| `text`              | `TextContent`                                    |
| `image`             | `ImageContent` with an inline `data:` URI        |
| `audio`             | `FileContent` (`audio.<ext>` from the MIME type) |
| embedded `resource` | `TextContent` (text) or `FileContent` (blob)     |
| `resource_link`     | `TextContent` describing the link                |

A text-only result is still a plain `str`, so existing servers are unaffected.
When media is present the result is a `list[Content]`, which then goes through
the same capability negotiation as a local tool's blocks — a protocol without
`tool_result_multimodal` raises `UnsupportedContentError` instead of dropping
the image (see [Tool Results](../concepts/tool.md#not-every-adapter-can-carry-every-block)).

## Tool Name Collisions

If an MCP tool name already exists in the tools manager, it is **remapped**
(`referred_<n>_<name>`) and the old tool is replaced — a warning is logged.
Use `get_client_by_tool_name(name)` to resolve a client from a (possibly
remapped) tool name.

## Next

[Model Adapters](adapters.md) — switch providers, or write your own adapter.
