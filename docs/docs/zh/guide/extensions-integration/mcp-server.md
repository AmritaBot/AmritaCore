# MCP 服务器

AmritaCore 内嵌 **Model Context Protocol 客户端**（`MCPClient` /
`MultiClientManager`），让任意 MCP 服务器成为工具来源。

## 服务器配置格式

服务器目标（`MCPServerInput`）可以是结构化的 [`MCPServerSpec`](../api-reference/classes/MCPServerSpec.md)、
`fastmcp` 的 `ClientTransport`，或旧版的 `str | Path` 脚本。

新代码推荐优先使用 `MCPServerSpec`，避免把密钥和请求头拼进 URL 与日志：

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

旧版字符串脚本写法依然兼容。远程服务器使用 **extra+transport** 语法
`EXTRA+PROTOCOL://[user:pwd@]host[:port]/path`，其中 `EXTRA` 选择传输类型，
`PROTOCOL` 是 `http` 或 `https`：

| 格式                                    | 传输             | 说明                                                         |
| --------------------------------------- | ---------------- | ------------------------------------------------------------ |
| `streamable+http(s)://host[:port]/path` | Streamable HTTP  | 当前 MCP HTTP 标准（推荐）                                   |
| `sse+http(s)://host[:port]/path`        | HTTP + SSE（旧版） | `user:pwd@` 变成 Basic Auth；单独的 `user@` 变成 bearer token |
| `sse://host[:port]/path`                | HTTP + SSE       | `sse+http://...` 的简写                                      |
| `stdio://["cmd","arg1",...]`            | 本地子进程       | JSON 数组：第一个元素是命令，其余是参数                      |
| `"path/to/server.py"`                   | 本地子进程       | 纯文件路径（stdio）                                          |
| `http(s)://...`                         | 自动检测         | 透传给 fastmcp，由它自动检测传输类型                         |

示例：

```python
"path/to/filesystem-server.py"  # stdio（文件路径）

'stdio://["uvx","mcp-server-git"]'  # stdio（命令）
"streamable+http://mcp.example.com/mcp"  # Streamable HTTP
"sse+http://mcp.example.com/sse"  # HTTP + SSE（旧版）
"sse://mcp.example.com/sse"  # sse+http 简写
"sse+https://user:pwd@mcp.example.com/sse"  # 带 Basic Auth 的 SSE
```

> **注意：** 传输关键字是 `streamable` 而不是 `stream`。像 `stream+http://...`
> 这样的 URL 不是可识别的 extra，会被透传给 fastmcp，而它无法解析——请改用
> `streamable+http(s)://`。

## 标准用法：`MCPServerSpec` 与 `MultiClientManager`

MCP 客户端改为显式管理，不再从 `FunctionConfig` 自动启动。每个
`MultiClientManager` 默认持有独立的 `MultiToolsManager`，并支持 `async with`
自动回收连接。需要把会话级 MCP 工具叠加到全局工具之上时，使用
[`CompositeToolsManager`](../api-reference/classes/CompositeToolsManager.md)：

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
    # 将会话级 MCP 工具叠加到全局工具之上（只读分层视图）。
    combined_tools = CompositeToolsManager(ToolsManager(), session_mcp.tools_manager)
```

通过会话的 `AbilityContext` 挂入 `session_mcp` 和 `combined_tools`
（见[数据后端](../concepts/data-backend.md)）。

## 全局单例：`ClientManager`

`ClientManager` 是继承自 `MultiClientManager` 的**单例**，默认绑定到全局
`ToolsManager()`：

```python
from amrita_core import ClientManager, MCPServerSpec

manager = ClientManager()  # 绑定全局 ToolsManager 的单例

# 立即注册并连接。
await manager.register(
    MCPServerSpec(
        name="local", transport="stdio", command="python", args=["path/to/server.py"]
    )
)

# 或批量（单个失败不影响其余）。
await manager.initialize_scripts_all(
    [
        "path/to/server-a.py",
        "sse+http://mcp.example.com/sse",
    ]
)

# 延迟：先注册，后连接。
manager.register_only(server_script="path/to/server-b.py")
await manager.initialize_all()
```

`MultiClientManager` 负责工具名到客户端的映射和冲突重映射，并提供
`get_client_by_name(name)`、`unregister_client(script, close=True)`、
`reinitialize_all()`、`update_tools(client)` 与 `aclose()`。

## 直接使用 `MCPClient`

单个服务器可直接用 `MCPClient`——适合测试或一次性集成：

```python
from amrita_core import MCPClient, MultiClientManager

client = MCPClient(
    "path/to/server.py",
    connection_ttl=120,  # 空闲 TTL 后关闭；-1 禁用
    name="fs",
    timeout=30.0,
)

# 绑定到管理器（注册 + 加载工具）。
await client.bound_to(MultiClientManager())

# 或绕过 agent 直接调用工具。
result = await client.simple_call("list_files", {"path": "/tmp"})
await client.aclose()
```

`connection_ttl` 控制空闲关闭：`ttl` 秒未使用后连接关闭，下次调用自动重连。
`-1` 保持常开。

**默认并发安全。** 每个服务器保持一条所有工具共享的常驻连接。`simple_call`
在底层 fastmcp `Client`（带引用计数的可重入上下文管理器）上用 `async with`
包裹调用——因此并行调用（如 agent 的工具 runner）绝不会互相拆掉连接。连接
只在最后一个活跃调用退出后才被回收，再由 TTL 任务释放。

## 多模态结果

MCP 工具返回的不只是文本，也可能是媒体。`simple_call` 会把服务端的内容块转成框架
的类型：

| MCP 块              | 转换结果                                       |
| ------------------- | ---------------------------------------------- |
| `text`              | `TextContent`                                  |
| `image`             | 带内联 `data:` URI 的 `ImageContent`           |
| `audio`             | `FileContent`（按 MIME 生成 `audio.<扩展名>`） |
| 嵌入 `resource`     | `TextContent`（文本）或 `FileContent`（二进制）|
| `resource_link`     | 描述该链接的 `TextContent`                     |

纯文本结果仍返回普通 `str`，已有服务器不受影响。含媒体时返回
`list[Content]`，之后与本地工具的内容块走同一套能力协商——协议没有
`tool_result_multimodal` 时会抛 `UnsupportedContentError`，而不是把图丢掉
（见[工具返回](../concepts/tool.md#并非每个适配器都能携带每种块)）。

## 工具名冲突

如果 MCP 工具名在工具管理器里已经存在，它会被**重映射**为
`referred_<n>_<name>`，旧工具被替换，并记一条 warning。用
`get_client_by_tool_name(name)` 从（可能已重命名的）工具名反查客户端。

## 下一步

[模型适配器](adapters.md)——切换 provider，或编写自己的适配器。
