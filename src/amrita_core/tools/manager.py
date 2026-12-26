import asyncio
import inspect
import json
import re
import typing
from asyncio import iscoroutinefunction
from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, overload

from typing_extensions import Self

from amrita_core.types.content import Content
from amrita_core.types.tool import TOOL_RESULT_CONTENT
from amrita_core.utils import did_you_mean_hint

from .models import (
    FunctionDefinitionSchema,
    ToolContext,
    ToolData,
    ToolFunctionSchema,
)
from .schema import function_definition_from_signature

T = typing.TypeVar("T")
_ToolFunc = typing.TypeVar("_ToolFunc", bound=Callable[..., Awaitable[Any]])


class MultiToolsManager:
    _models: dict[str, ToolData]
    _disabled_tools: set[
        str
    ]  # Disabled tools, has_tool and get_tool will not return disabled tools

    def __init__(self):
        super().__init__()
        self._models = {}
        self._disabled_tools = set()

    def has_tool(self, name: str) -> bool:
        return False if name in self._disabled_tools else name in self._models

    @overload
    def get_tool(self, name: str) -> ToolData | None: ...
    @overload
    def get_tool(self, name: str, default: T) -> ToolData | T: ...
    def get_tool(self, name: str, default: T = None) -> ToolData | T | None:
        if not self.has_tool(name):
            return default
        tool: ToolData = self._models[name]
        return tool if tool.enable_if() else default

    @overload
    def get_tool_meta(self, name: str) -> ToolFunctionSchema | None: ...
    @overload
    def get_tool_meta(self, name: str, default: T) -> ToolFunctionSchema | T: ...
    def get_tool_meta(
        self, name: str, default: T | None = None
    ) -> ToolFunctionSchema | T | None:
        func_data = self.get_tool(name)
        if func_data is None:
            return default
        if isinstance(func_data, ToolData):
            return func_data.data
        return default

    @overload
    def get_tool_func(
        self, name: str, default: T
    ) -> (
        Callable[[dict[str, Any]], Awaitable[TOOL_RESULT_CONTENT]]
        | Callable[[ToolContext], Awaitable[TOOL_RESULT_CONTENT | None]]
        | T
    ): ...
    @overload
    def get_tool_func(
        self,
        name: str,
    ) -> (
        Callable[[dict[str, Any]], Awaitable[TOOL_RESULT_CONTENT]]
        | Callable[[ToolContext], Awaitable[TOOL_RESULT_CONTENT | None]]
        | None
    ): ...
    def get_tool_func(
        self, name: str, default: T | None = None
    ) -> (
        Callable[[dict[str, Any]], Awaitable[TOOL_RESULT_CONTENT]]
        | Callable[[ToolContext], Awaitable[TOOL_RESULT_CONTENT | None]]
        | T
        | None
    ):
        func_data = self.get_tool(name)
        if func_data is None:
            return default
        if isinstance(func_data, ToolData):
            return func_data.func
        return default

    def get_tools(self) -> dict[str, ToolData]:
        return {
            name: data
            for name, data in self._models.items()
            if (name not in self._disabled_tools and data.enable_if())
        }

    def tools_meta(self) -> dict[str, ToolFunctionSchema]:
        return {
            k: v.data
            for k, v in self._models.items()
            if (k not in self._disabled_tools and v.enable_if())
        }

    def tools_meta_dict(self, **kwargs) -> dict[str, dict[str, Any]]:
        return {
            k: v.data.model_dump(**kwargs)
            for k, v in self._models.items()
            if (k not in self._disabled_tools and v.enable_if())
        }

    def register_tool(self, tool: ToolData) -> None:
        if tool.data.function.name not in self._models:
            self._models[tool.data.function.name] = tool
        else:
            raise ValueError(f"Tool '{tool.data.function.name}' already exists.")

    def remove_tool(self, name: str) -> None:
        self._models.pop(name, None)
        if name in self._disabled_tools:
            self._disabled_tools.remove(name)

    def enable_tool(self, name: str) -> None:
        if name in self._disabled_tools:
            self._disabled_tools.remove(name)
        else:
            hint = did_you_mean_hint(name, list(self._disabled_tools))
            raise ValueError(f"Tool '{name}' is not disabled.{hint}")

    def disable_tool(self, name: str) -> None:
        if self.has_tool(name):
            self._disabled_tools.add(name)
        else:
            hint = did_you_mean_hint(name, list(self._models.keys()))
            raise ValueError(
                f"Tool '{name}' does not exist or has been disabled.{hint}"
            )

    @property
    def disabled_tools(self) -> frozenset[str]:
        """Read-only view of currently disabled tool names."""
        return frozenset(self._disabled_tools)

    def get_disabled_tools(self) -> list[str]:
        return list(self._disabled_tools)

    def clear(self) -> None:
        """Remove all registered tools and reset disabled tool state."""
        self._models.clear()
        self._disabled_tools.clear()

    def is_concurrency_safe(self, name: str, arguments: dict[str, Any]) -> bool:
        """Tell whether one call may run alongside its sibling calls.

        Reads the registration directly instead of going through
        :meth:`get_tool`, so an ``enable_if`` predicate with side effects or a
        cost is not evaluated a second time at scheduling time. A tool that is
        absent or disabled is reported unsafe: the scheduler then isolates the
        call instead of letting it overlap.

        Args:
            name: Registered tool name.
            arguments: Parsed call arguments.

        Returns:
            True only when the registration declares the call safe.
        """
        tool: ToolData | None = self._models.get(name)
        if tool is None or name in self._disabled_tools:
            return False
        return tool.is_concurrency_safe(arguments)


class CompositeToolsManager(MultiToolsManager):
    """Read-only layered view over multiple :class:`MultiToolsManager` instances.

    Later managers take precedence on name collisions, matching dict overlay
    semantics (e.g. ``CompositeToolsManager(global_tools, session_tools)``).
    Local ``disable_tool`` / ``enable_tool`` calls mask tools on this view
    without mutating any underlying manager.
    """

    def __init__(self, *managers: MultiToolsManager) -> None:
        super().__init__()
        self._managers: tuple[MultiToolsManager, ...] = managers

    @property
    def managers(self) -> tuple[MultiToolsManager, ...]:
        return self._managers

    def has_tool(self, name: str) -> bool:
        if name in self._disabled_tools:
            return False
        return any(manager.has_tool(name) for manager in self._managers)

    @overload
    def get_tool(self, name: str) -> ToolData | None: ...
    @overload
    def get_tool(self, name: str, default: T) -> ToolData | T: ...
    def get_tool(self, name: str, default: T | None = None) -> ToolData | T | None:
        if name in self._disabled_tools:
            return default
        for manager in reversed(self._managers):
            if manager.has_tool(name):
                return manager.get_tool(name, default)
        return default

    def get_tools(self) -> dict[str, ToolData]:
        merged: dict[str, ToolData] = {}
        for manager in self._managers:
            merged.update(manager.get_tools())
        if self._disabled_tools:
            for name in self._disabled_tools:
                merged.pop(name, None)
        return merged

    def tools_meta(self) -> dict[str, ToolFunctionSchema]:
        return {k: v.data for k, v in self.get_tools().items()}

    def tools_meta_dict(self, **kwargs) -> dict[str, dict[str, Any]]:
        return {k: v.data.model_dump(**kwargs) for k, v in self.get_tools().items()}

    def register_tool(self, tool: ToolData) -> None:
        raise TypeError(
            "CompositeToolsManager is a read-only view; mutate an underlying manager instead."
        )

    def remove_tool(self, name: str) -> None:
        raise TypeError(
            "CompositeToolsManager is a read-only view; mutate an underlying manager instead."
        )

    def clear(self) -> None:
        raise TypeError(
            "CompositeToolsManager is a read-only view; mutate an underlying manager instead."
        )

    def disable_tool(self, name: str) -> None:
        if self.has_tool(name):
            self._disabled_tools.add(name)
        else:
            hint = did_you_mean_hint(name, list(self.get_tools().keys()))
            raise ValueError(
                f"Tool '{name}' does not exist or has been disabled.{hint}"
            )

    def is_concurrency_safe(self, name: str, arguments: dict[str, Any]) -> bool:
        if name in self._disabled_tools:
            return False
        for manager in reversed(self._managers):
            if manager.has_tool(name):
                return manager.is_concurrency_safe(name, arguments)
        return False


class ToolsManager(MultiToolsManager):
    _instance = None
    _initialized = False

    def __new__(cls) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self) -> None:
        if not self.__class__._initialized:
            super().__init__()
            self.__class__._initialized = True


def _parse_google_docstring(docstring: str | None) -> tuple[str, dict[str, str]]:
    """
    Parse Google-style docstring to extract function description and parameter descriptions.Yes, just like this function's doc.

    Args:
        docstring: The docstring to parse

    Returns:
        A tuple containing (function_description, parameter_descriptions_dict)
    """
    if not docstring:
        return "(no description provided for this tool)", {}

    lines = [line.strip() for line in docstring.split("\n") if line.strip()]
    args_start_idx = -1
    for i, line in enumerate(lines):
        # The section header may be "Args:" or its translated form.
        if line.lower().startswith("args:") or line.lower().startswith("参数:"):
            args_start_idx = i
            break
    if args_start_idx != -1:
        func_desc_lines: list[str] = lines[:args_start_idx]
        func_desc: str = " ".join(func_desc_lines).strip()
        args_lines: list[str] = lines[args_start_idx + 1 :]
    else:
        func_desc = " ".join(lines).strip()
        args_lines = []

    param_descriptions = {}
    param_pattern = r"^([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:\(([^)]+)\))?\s*:\s*(.*)"

    for line in args_lines:
        match = re.match(param_pattern, line)
        if match:
            param_name = match.group(1)
            param_desc = match.group(3).strip()

            if param_desc:
                param_descriptions[param_name] = param_desc
            else:
                param_descriptions[param_name] = f"Parameter {param_name}"

    if not func_desc:
        func_desc = "(no description provided for this tool)"

    return func_desc, param_descriptions


def _is_content_list(value: object) -> bool:
    """Whether a return value is a list of ``Content`` blocks (a multimodal tool result)."""
    return isinstance(value, list) and all(isinstance(i, Content) for i in value)


def simple_tool(
    func: Callable[..., Any | Awaitable[Any]],
) -> Callable[[dict[str, Any]], Awaitable[TOOL_RESULT_CONTENT]]:
    """
    A decorator that creates a ToolData object based on the function signature and annotations.
    It automatically generates parameter descriptions and metadata.

    Supported Types:
    - Basic types: str, int, float, bool
    - Pydantic BaseModel classes (for complex object structures), for this, please write a model with a description.
    - List[T] where T is a supported type (single-level containers only)
    - Optional[T] (equivalent to Union[T, None])

    Unsupported Types (will raise ValueError):
    - Dict types (use Pydantic models instead for object structures)
    - Nested containers (e.g., List[List[str]], Dict[str, List[int]])
    - Union types with multiple non-None types (e.g., Union[str, int])
    - Any or object types
    - Custom types not covered above

    Concurrency:

        A tool registered this way is assumed stateless and therefore safe to
        overlap with its siblings. The decorator has no way to carry a safety
        declaration, so a tool that mutates shared state must be registered with
        :func:`on_tools` and ``concurrency_safe=False`` instead.

    Example:

        ```python
        @simple_tool
        def add(a: int, b: int) -> int:
            \"\"\"Add two numbers together.

            Args:
                a (int): The first number.
                b (int): The second number.

            Returns:
                int: The sum of the two numbers.
            \"\"\"
            return a + b
        ```
    """
    signature: inspect.Signature = inspect.signature(func)
    func_desc, param_descriptions = _parse_google_docstring(func.__doc__)
    function_def = function_definition_from_signature(
        func, description=func_desc, parameter_descriptions=param_descriptions
    )

    @on_tools(function_def, strict=True)
    @wraps(func)
    async def tool_wrapper(params: dict[str, Any]) -> TOOL_RESULT_CONTENT:
        bound_args: inspect.BoundArguments = signature.bind(**params)
        bound_args.apply_defaults()

        result: Any = (
            await func(**bound_args.arguments)
            if iscoroutinefunction(func)
            else await asyncio.to_thread(func, **bound_args.arguments)
        )

        # Pass content blocks through: serializing them would leave only base64 text for the model.
        if _is_content_list(result):
            return result
        # Convert result to string as expected by the schema
        return (
            json.dumps(result, indent=4, ensure_ascii=False)
            if isinstance(
                result,
                (
                    list,
                    dict,
                ),
            )
            else str(result)
        )

    return tool_wrapper


def on_tools(
    data: FunctionDefinitionSchema,
    custom_run: bool = False,
    strict: bool = False,
    enable_if: Callable[[], bool] = lambda: True,
    bound_to: MultiToolsManager | None = None,
    concurrency_safe: bool | Callable[[dict[str, Any]], bool] = True,
) -> Callable[[_ToolFunc], _ToolFunc]:
    """Tool registration decorator

    Args:
        data (FunctionDefinitionSchema): Function metadata
        custom_run (bool, optional): Whether to enable custom run mode. Defaults to False.
        strict (bool, optional): Whether to enable strict mode. Defaults to False.
        enable_if (Callable[[], bool], optional): Whether the tool is offered right now. Defaults to always.
        bound_to (MultiToolsManager | None, optional): Bound to tools manager. Defaults to None.
        concurrency_safe (bool | Callable[[dict[str, Any]], bool], optional):
            Whether calls of this tool may overlap sibling calls in one tool
            round. A callable decides per call from its parsed arguments.
            Defaults to True; declare False for tools that mutate shared state.
    """

    def decorator(func: _ToolFunc) -> _ToolFunc:
        tool_data = ToolData(
            func=func,
            data=ToolFunctionSchema(function=data, type="function", strict=strict),
            custom_run=custom_run,
            enable_if=enable_if,
            concurrency_safe=concurrency_safe,
        )
        tm = bound_to or ToolsManager()
        tm.register_tool(tool_data)
        return func

    return decorator
