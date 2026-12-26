from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from unittest.mock import MagicMock

import pytest

from amrita_core.tools.manager import (
    CompositeToolsManager,
    MultiToolsManager,
    ToolsManager,
    _parse_google_docstring,
    on_tools,
    simple_tool,
)
from amrita_core.tools.models import (
    FunctionDefinitionSchema,
    FunctionParametersSchema,
    ToolData,
    ToolFunctionSchema,
)
from amrita_core.tools.schema import python_type_to_property_schema


class TestMultiToolsManager:
    @pytest.fixture
    def manager(self) -> MultiToolsManager:
        manager = MultiToolsManager()
        manager._models = {}
        manager._disabled_tools = set()
        return manager

    def test_initialization(self):
        manager = MultiToolsManager()
        assert manager._models == {}
        assert manager._disabled_tools == set()

    def test_has_tool(self, manager: MultiToolsManager):
        assert not manager.has_tool("nonexistent_tool")

        tool_data = MagicMock()
        tool_data.data.function.name = "test_tool"
        manager.register_tool(tool_data)

        assert manager.has_tool("test_tool")
        assert not manager.has_tool("other_tool")

    def test_register_and_get_tool(self, manager: MultiToolsManager):
        func_mock = MagicMock()
        func_mock.return_value = "test result"

        function_def = FunctionDefinitionSchema(
            name="test_tool",
            description="Test tool description",
            parameters=FunctionParametersSchema(type="object", properties={}),
        )

        tool_data = ToolData(
            func=func_mock,
            data=ToolFunctionSchema(
                function=function_def, type="function", strict=False
            ),
        )

        manager.register_tool(tool_data)

        retrieved_tool = manager.get_tool("test_tool")
        assert retrieved_tool is not None
        assert retrieved_tool == tool_data
        assert retrieved_tool.func == func_mock

        assert manager.get_tool("nonexistent_tool") is None
        assert manager.get_tool("nonexistent_tool", "default") == "default"

    def test_remove_tool(self, manager: MultiToolsManager):
        tool_data = MagicMock()
        tool_data.data.function.name = "test_tool"
        manager.register_tool(tool_data)

        assert manager.has_tool("test_tool")

        manager.remove_tool("test_tool")

        assert not manager.has_tool("test_tool")

    def test_disable_enable_tool(self, manager: MultiToolsManager):
        tool_data = MagicMock()
        tool_data.data.function.name = "test_tool"
        manager.register_tool(tool_data)

        assert manager.has_tool("test_tool")
        assert manager.get_tool("test_tool") is not None

        manager.disable_tool("test_tool")

        assert not manager.has_tool("test_tool")
        assert manager.get_tool("test_tool") is None

        manager.enable_tool("test_tool")

        assert manager.has_tool("test_tool")
        assert manager.get_tool("test_tool") is not None

    def test_get_disabled_tools(self, manager: MultiToolsManager):
        tool_data = MagicMock()
        tool_data.data.function.name = "test_tool"
        manager.register_tool(tool_data)

        manager.disable_tool("test_tool")

        disabled_tools = manager.get_disabled_tools()
        assert "test_tool" in disabled_tools

    def test_get_tools_and_meta(self, manager: MultiToolsManager):
        tool_data = MagicMock()
        tool_data.data.function.name = "test_tool"
        manager.register_tool(tool_data)

        tools = manager.get_tools()
        assert "test_tool" in tools
        assert tools["test_tool"] == tool_data

        meta = manager.tools_meta()
        assert "test_tool" in meta

        meta_dict = manager.tools_meta_dict()
        assert "test_tool" in meta_dict


class TestToolsManagerSingleton:
    def test_singleton_behavior(self):
        # Clean up ToolsManager before test
        manager = ToolsManager()
        manager._models.clear()
        manager._disabled_tools.clear()

        manager1 = ToolsManager()
        manager2 = ToolsManager()
        assert manager1 is manager2

        tool_data = MagicMock()
        tool_data.data.function.name = "shared_tool"
        manager1.register_tool(tool_data)

        assert manager2.has_tool("shared_tool")

        # Clean up after test
        manager1.remove_tool("shared_tool")


def test_parse_google_docstring():
    def sample_function():
        """This is a sample function.

        Args:
            param1 (int): The first parameter.
            param2 (str): The second parameter.

        Returns:
            bool: The return value.
        """

    desc, params = _parse_google_docstring(sample_function.__doc__)

    assert "This is a sample function" in desc
    assert "param1" in params
    assert "param2" in params
    assert params["param1"] == "The first parameter."
    assert params["param2"] == "The second parameter."


def test_python_type_to_property_schema():
    ns = globals()
    assert python_type_to_property_schema(str, ns).type == "string"
    assert python_type_to_property_schema(int, ns).type == "integer"
    assert python_type_to_property_schema(float, ns).type == "number"
    assert python_type_to_property_schema(bool, ns).type == "boolean"
    with pytest.raises(ValueError):  # noqa: PT011
        python_type_to_property_schema(list, globalns=ns)
    with pytest.raises(ValueError):  # noqa: PT011
        python_type_to_property_schema(dict, ns)
    with pytest.raises(ValueError):  # noqa: PT011
        python_type_to_property_schema(Any, ns)


def test_python_type_to_property_schema_literal():
    """Test Literal type support in python_type_to_property_schema."""
    ns = globals()

    # Literal[string] -> string type + enum
    schema = python_type_to_property_schema(Literal["a", "b", "c"], ns)
    assert schema.type == "string"
    assert schema.enum == ["a", "b", "c"]

    # Literal[int] -> integer type + enum
    schema = python_type_to_property_schema(Literal[1, 2, 3], ns)
    assert schema.type == "integer"
    assert schema.enum == [1, 2, 3]

    # Literal[float] -> number type + enum
    schema = python_type_to_property_schema(Literal[1.0, 2.5, 3.14], ns)
    assert schema.type == "number"
    assert schema.enum == [1.0, 2.5, 3.14]

    # Literal[bool] -> boolean type + enum
    schema = python_type_to_property_schema(Literal[True, False], ns)
    assert schema.type == "boolean"
    assert schema.enum == [True, False]

    # Literal with custom description
    schema = python_type_to_property_schema(Literal["x", "y"], ns, "choose an axis")
    assert schema.type == "string"
    assert schema.enum == ["x", "y"]
    assert schema.description == "choose an axis"

    # Mixed types should raise TypeError
    with pytest.raises(TypeError, match="homogeneous"):
        python_type_to_property_schema(Literal["a", 1], ns)

    # Empty Literal should raise ValueError
    with pytest.raises(ValueError, match="at least one value"):
        python_type_to_property_schema(Literal[()], ns)  # type: ignore[arg-type]

    # Literal with a single value
    schema = python_type_to_property_schema(Literal["only"], ns)
    assert schema.type == "string"
    assert schema.enum == ["only"]


def test_on_tools_decorator():
    # Clean up ToolsManager before test
    manager = ToolsManager()
    manager._instance = None

    function_def = FunctionDefinitionSchema(
        name="decorated_tool1",
        description="A decorated tool",
        parameters=FunctionParametersSchema(type="object", properties={}),
    )

    @on_tools(function_def)
    async def test_function(params):
        return "result"

    tool = manager.get_tool("decorated_tool1")
    assert tool is not None
    assert tool.data.function.name == "decorated_tool1"

    manager.remove_tool("decorated_tool1")


@pytest.mark.asyncio
async def test_simple_tool_decorator():
    # Clean up ToolsManager before test
    manager = ToolsManager()
    manager._models.clear()
    manager._disabled_tools.clear()

    @simple_tool
    def add_number(a: int, b: int) -> int:
        """Add two numbers together.

        Args:
            a (int): The first number.
            b (int): The second number.

        Returns:
            int: The sum of the two numbers.
        """
        return a + b

    tool = manager.get_tool("add_number")

    if tool is not None:
        func = cast(Callable[[dict[str, Any]], Awaitable[Any]], tool.func)
        result = await func({"a": 5, "b": 3})
        assert result == "8"  # Note: simple_tool converts result to string

    manager.remove_tool("add_number")


def _make_tool_data(
    name: str,
    *,
    description: str = "desc",
    concurrency_safe: bool = True,
) -> ToolData:
    async def _noop(_params: dict[str, Any]) -> str:
        return name

    return ToolData(
        func=_noop,
        data=ToolFunctionSchema(
            function=FunctionDefinitionSchema(
                name=name,
                description=description,
                parameters=FunctionParametersSchema(type="object", properties={}),
            ),
            type="function",
            strict=False,
        ),
        concurrency_safe=concurrency_safe,
    )


class TestCompositeToolsManager:
    def test_layered_lookup_and_precedence(self):
        base = MultiToolsManager()
        overlay = MultiToolsManager()
        base_shared = _make_tool_data(
            "shared", description="base", concurrency_safe=True
        )
        overlay_shared = _make_tool_data(
            "shared", description="overlay", concurrency_safe=False
        )
        base_only = _make_tool_data("base_only", description="only in base")
        overlay_only = _make_tool_data("overlay_only", description="only in overlay")

        base.register_tool(base_shared)
        base.register_tool(base_only)
        overlay.register_tool(overlay_shared)
        overlay.register_tool(overlay_only)

        composite = CompositeToolsManager(base, overlay)
        assert composite.managers == (base, overlay)
        assert composite.has_tool("base_only")
        assert composite.has_tool("overlay_only")
        assert composite.has_tool("shared")
        assert not composite.has_tool("missing")

        # Later manager takes precedence on collisions.
        assert composite.get_tool("shared") is overlay_shared
        assert composite.get_tool("base_only") is base_only
        assert composite.get_tool("missing", "fallback") == "fallback"

        merged = composite.get_tools()
        assert set(merged.keys()) == {"base_only", "overlay_only", "shared"}
        assert merged["shared"] is overlay_shared
        assert composite.tools_meta()["shared"].function.description == "overlay"
        assert "shared" in composite.tools_meta_dict()

        # Concurrency safety follows the winning layer.
        assert composite.is_concurrency_safe("shared", {}) is False
        assert composite.is_concurrency_safe("base_only", {}) is True
        assert composite.is_concurrency_safe("missing", {}) is False

    def test_local_disable_does_not_mutate_underlying(self):
        base = MultiToolsManager()
        base.register_tool(_make_tool_data("tool_a", concurrency_safe=True))
        composite = CompositeToolsManager(base)

        composite.disable_tool("tool_a")
        assert not composite.has_tool("tool_a")
        assert composite.get_tool("tool_a") is None
        assert "tool_a" not in composite.get_tools()
        assert composite.is_concurrency_safe("tool_a", {}) is False
        assert base.has_tool("tool_a")

        composite.enable_tool("tool_a")
        assert composite.has_tool("tool_a")

        with pytest.raises(ValueError, match="does not exist or has been disabled"):
            composite.disable_tool("nonexistent")

    def test_read_only_mutations_raise(self):
        composite = CompositeToolsManager(MultiToolsManager())
        with pytest.raises(TypeError, match="read-only"):
            composite.register_tool(_make_tool_data("x"))
        with pytest.raises(TypeError, match="read-only"):
            composite.remove_tool("x")
