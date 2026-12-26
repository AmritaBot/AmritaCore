# CompositeToolsManager

`CompositeToolsManager` 是叠加多个 [`MultiToolsManager`](MultiToolsManager.md) 实例的只读分层视图。

## 概述

当工具名发生冲突时，后传入的管理器优先级更高，语义与字典覆盖一致（例如 `CompositeToolsManager(global_tools, session_tools)` 可让会话级 MCP 工具覆盖全局工具，同时不修改任何底层注册表）。在视图上调用 `disable_tool()` / `enable_tool()` 只会影响当前视图的屏蔽状态。

## 属性

- `managers` (`tuple[MultiToolsManager, ...]`)：按叠加顺序排列的底层工具管理器元组
- `disabled_tools` (`frozenset[str]`)：当前视图中被屏蔽的工具名称只读集合

## 方法

- `__init__(*managers: MultiToolsManager) -> None`：基于一个或多个管理器构建分层视图
- `has_tool(name: str) -> bool`：任意底层管理器包含该工具且未被当前视图屏蔽时返回 `True`
- `get_tool(name: str, default=None) -> ToolData | None`：按最高优先级解析工具
- `get_tools() -> dict[str, ToolData]`：合并后的全部可见工具字典
- `tools_meta() -> dict[str, ToolFunctionSchema]`：全部可见工具的元数据模式
- `tools_meta_dict(**kwargs) -> dict[str, dict[str, Any]]`：转储为字典的全部可见工具元数据
- `disable_tool(name: str) -> None`：在当前视图中屏蔽可见工具，不修改底层管理器
- `enable_tool(name: str) -> None`：解除当前视图中的工具屏蔽
- `is_concurrency_safe(name: str, arguments: dict[str, Any]) -> bool`：委托给拥有该工具的最高优先级管理器判断并发安全性
- `register_tool(...)` / `remove_tool(...)` / `clear()`：始终抛出 `TypeError`（请直接修改底层管理器）

## 示例

```python
from amrita_core import CompositeToolsManager, MultiClientManager, ToolsManager

async with MultiClientManager() as session_mcp:
    await session_mcp.register("streamable+https://mcp.example.com/mcp")
    combined = CompositeToolsManager(ToolsManager(), session_mcp.tools_manager)
    print(list(combined.get_tools().keys()))
```
