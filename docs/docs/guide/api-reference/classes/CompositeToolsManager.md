# CompositeToolsManager

`CompositeToolsManager` is a read-only layered view over multiple [`MultiToolsManager`](MultiToolsManager.md) instances.

## Overview

Later managers take precedence on tool name collisions, matching dict overlay semantics (for example, `CompositeToolsManager(global_tools, session_tools)` lets session-scoped MCP tools override global tools without mutating either registry). Local `disable_tool()` / `enable_tool()` calls mask tools only on this view.

## Properties

- `managers` (`tuple[MultiToolsManager, ...]`): Underlying tool managers in overlay order
- `disabled_tools` (`frozenset[str]`): Read-only view of tool names masked on this composite view

## Methods

- `__init__(*managers: MultiToolsManager) -> None`: Build a layered view from one or more managers
- `has_tool(name: str) -> bool`: Whether any underlying manager provides `name` and it is not masked locally
- `get_tool(name: str, default=None) -> ToolData | None`: Resolve `name` from the highest-precedence manager
- `get_tools() -> dict[str, ToolData]`: Merged dictionary of all visible tools
- `tools_meta() -> dict[str, ToolFunctionSchema]`: Schemas of all visible tools
- `tools_meta_dict(**kwargs) -> dict[str, dict[str, Any]]`: Dumped schemas of all visible tools
- `disable_tool(name: str) -> None`: Mask a visible tool on this view without mutating underlying managers
- `enable_tool(name: str) -> None`: Unmask a previously masked tool
- `is_concurrency_safe(name: str, arguments: dict[str, Any]) -> bool`: Delegate concurrency safety check to the highest-precedence manager owning `name`
- `register_tool(...)` / `remove_tool(...)` / `clear()`: Always raise `TypeError` (mutate an underlying manager instead)

## Example

```python
from amrita_core import CompositeToolsManager, MultiClientManager, ToolsManager

async with MultiClientManager() as session_mcp:
    await session_mcp.register("streamable+https://mcp.example.com/mcp")
    combined = CompositeToolsManager(ToolsManager(), session_mcp.tools_manager)
    print(list(combined.get_tools().keys()))
```
