# MCPServerSpec

`MCPServerSpec` 是描述单个 MCP 服务器连接的结构化 Pydantic 配置模型。

## 概述

相比把凭据或请求头拼进 URL 字符串，推荐优先使用 `MCPServerSpec`：密钥不会出现在 URL 和日志中，同时可以直接注入自定义 `httpx` 客户端工厂或 `Auth` 对象。导入 `MCPServerSpec` 时不会触发 `fastmcp` 加载。

`MCPServerInput` 是 `MCPClient` 与 `MultiClientManager` 接受的输入类型别名：`str | Path | MCPServerSpec | ClientTransport`。

## 属性

- `name` (`str | None`)：用于索引查找与日志输出的逻辑标识。默认 `None`
- `transport` (`Literal["streamable", "sse", "stdio", "auto"]`)：传输模式。默认 `"auto"`
- `url` (`str | None`)：HTTP/SSE 传输的端点 URL。`transport` 为 `"streamable"` 或 `"sse"` 时必填
- `command` (`str | None`)：stdio 传输的可执行命令。`transport` 为 `"stdio"` 时必填
- `args` (`list[str]`)：stdio 传输的命令参数列表。默认 `[]`
- `env` (`dict[str, str] | None`)：stdio 子进程的可选环境变量
- `cwd` (`str | None`)：stdio 子进程的可选工作目录
- `auth` (`SecretStr | str | tuple[str, str] | Any | None`)：鉴权配置——`SecretStr`/`str` 表示 Bearer Token（或 `"oauth"`），`(username, password)` 表示 Basic Auth，也可直接传 `fastmcp`/`httpx` Auth 对象
- `headers` (`dict[str, str] | None`)：HTTP/SSE 传输的附加静态请求头
- `httpx_client_factory` (`Callable[..., Any] | None`)：透传给 `fastmcp` HTTP/SSE 传输的客户端工厂，用于共享连接池
- `verify` (`Any`)：透传给 HTTP/SSE 传输的 SSL 校验配置
- `connection_ttl` (`int`)：空闲连接存活时间（秒，`>= -1`；`-1` 表示常驻不自动关闭）。默认 `60`
- `timeout` (`float | None`)：可选单次请求超时时间（秒，`> 0`），透传给 `fastmcp.Client`
- `identifier` (`str`，只读属性)：稳定且脱敏的标识符，用于索引与日志

## 校验规则

- `transport="stdio"` 时必须提供非空的 `command`。
- `transport="streamable"` 或 `"sse"` 时必须提供非空的 `url`。
- `transport="auto"` 时必须且只能提供 `url` 或 `command` 之一。

## 示例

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

## 相关文档

- [`MCPClient`](MCPClient.md) — 单个 MCP 服务器客户端
- [`MultiClientManager`](MultiClientManager.md) — 隔离式多 MCP 客户端管理器
- [MCP 服务器](../../extensions-integration/mcp-server.md) — 端到端集成指南
