"""AmritaCore — A lightweight Agent runtime.

AmritaCore is a lightweight Agent runtime built on top of AmritaSense, providing
native async streaming, tool integration, event hooks, and memory management.
This module is the unified entry point for the AmritaCore library, organized
by functional domain:

Core Components
    - **Config**: AmritaConfig, get_config, set_config
    - **Preset Management**: PresetManager, PresetReport, ModelPreset, ModelConfig
    - **Chat Management**: ChatManager, ChatObject, ChatObjectMeta, SuspendEnum
    - **Interaction**: InteractionInbox, InteractionSpec, OfferResult, PendingInput,
      RevokeStatus, StopMode, StopResult (`chat.interaction`)
    - **Agent Strategy**: AgentStrategy, AgentRuntime, create_agent

Type System
    - **Message**: BaseModel, UniResponse, UniResponseUsage
    - **Tools**: ToolCall, ToolResult, ToolFunctionSchema, FunctionDefinitionSchema,
      FunctionParametersSchema, FunctionPropertySchema, ToolContext, ToolData
    - **Content**: TextContent, Function, MemoryModel

Backends & Contexts
    - **Backends**: AbilityBackend, MemoryBackend, LegacyBackend, BackendSlots
    - **Contexts**: AbilityContext

Event Hooks
    - **Events**: CompletionEvent, PreCompletionEvent, EventTypeEnum
    - **Registration**: on_completion, on_event, on_precompletion

Tool System
    - **Management**: CompositeToolsManager, MultiToolsManager, ToolsManager, on_tools, simple_tool
    - **Schema**: function_definition_from_pydantic
    - **MCP**: mcp, MCPClient, MultiClientManager, ClientManager, MCPServerSpec, MCPServerInput, MCPTransportType

Chat API
    - call_completion, tools_caller, text_generator, get_last_response

Initialization
    - load_amrita(): Initialize built-in components
    - minimal_init(): Minimal initialization

Note: AmritaCore must NOT be run in Python optimized mode (-O / --optimize).
"""

if not __debug__:  # fast-fail in optimized mode
    raise RuntimeError(
        "AmritaCore is running in optimized mode, which will affect functionality. Please run without -O or --optimize flag."
    )
import importlib

from amrita_sense.logging import debug_log, logger
from amrita_sense.streaming import SuspendObjectStream

from amrita_core.base.backend import BillingBackend, NullBillingBackend

from . import adapters
from .agent.functions import AgentRuntime, create_agent
from .agent.strategy import AgentStrategy
from .base.backend import AbilityBackend, BackendSlots, MemoryBackend
from .builtins.backends import LegacyBackend
from .chatmanager import ChatManager, ChatObject, ChatObjectMeta, SuspendEnum
from .config import AmritaConfig, ResponseConfig, get_config, set_config
from .contexts import AbilityContext
from .hook.event import (
    CompletionEvent,
    CompletionFallbackContext,
    EmbeddingFallbackContext,
    EventTypeEnum,
    PreCompletionEvent,
    ToolsFallbackContext,
)
from .hook.on import on_completion, on_event, on_precompletion
from .interaction import (
    InteractionInbox,
    InteractionMetadata,
    InteractionSpec,
    OfferResult,
    PendingInput,
    RevokeStatus,
    StopMode,
    StopResult,
)
from .libchat import (
    agentic_call_completion,
    call_completion,
    filter_multimodal,
    get_last_response,
    text_generator,
    tools_caller,
)
from .preset import PresetManager, PresetReport
from .tools import mcp
from .tools.manager import (
    CompositeToolsManager,
    MultiToolsManager,
    ToolsManager,
    on_tools,
    simple_tool,
)
from .tools.mcp import ClientManager, MCPClient, MultiClientManager
from .tools.mcp_spec import MCPServerInput, MCPServerSpec, MCPTransportType
from .tools.models import (
    FunctionDefinitionSchema,
    FunctionParametersSchema,
    FunctionPropertySchema,
    ToolContext,
    ToolData,
    ToolFunctionSchema,
)
from .tools.schema import function_definition_from_pydantic
from .types import (
    STOP_REASON,
    Annotation,
    AudioOutput,
    BaseModel,
    BaseOutputItem,
    BillingRecord,
    Citation,
    FileOutput,
    Function,
    ImageOutput,
    MemoryModel,
    MetricSource,
    ModelConfig,
    ModelInfo,
    ModelPreset,
    RateConfig,
    ReasoningOutput,
    RefusalOutput,
    RequestMetadata,
    ResponseItem,
    ResponseLogProbs,
    ResponseMetrics,
    ResponseSafety,
    ResponseStatus,
    SafetyRating,
    ServerToolCallOutput,
    ServerToolResultOutput,
    TextContent,
    TextOutput,
    TokenLogprob,
    TokenProbability,
    ToolCall,
    ToolCallOutput,
    ToolResult,
    UniResponse,
    UniResponseUsage,
    UnknownOutput,
)
from .utils import side_effect_import


async def load_amrita() -> None:
    """Initialize AmritaCore built-in components."""
    logger.info("Loading AmritaCore built-in components......")


async def minimal_init(config: AmritaConfig | None = None) -> None:
    set_config(config if config is not None else AmritaConfig())
    await load_amrita()


logger.info("Loading adapters......")

# Imported for their registration side effect; optional SDK adapters load on first lookup.
importlib.import_module(".adapters.openai", __name__)
importlib.import_module(".adapters.openai_responses", __name__)

__all__ = [
    "STOP_REASON",
    "AbilityBackend",
    "AbilityContext",
    "AgentRuntime",
    "AgentStrategy",
    "Annotation",
    "AudioOutput",
    "BackendSlots",
    "BaseModel",
    "BaseOutputItem",
    "BillingBackend",
    "BillingRecord",
    "ChatManager",
    "ChatObject",
    "ChatObjectMeta",
    "Citation",
    "ClientManager",
    "CompletionEvent",
    "CompletionFallbackContext",
    "CompositeToolsManager",
    "EmbeddingFallbackContext",
    "EventTypeEnum",
    "FileOutput",
    "Function",
    "FunctionDefinitionSchema",
    "FunctionParametersSchema",
    "FunctionPropertySchema",
    "ImageOutput",
    "InteractionInbox",
    "InteractionMetadata",
    "InteractionSpec",
    "LegacyBackend",
    "MCPClient",
    "MCPServerInput",
    "MCPServerSpec",
    "MCPTransportType",
    "MemoryBackend",
    "MemoryModel",
    "MetricSource",
    "ModelConfig",
    "ModelInfo",
    "ModelPreset",
    "MultiClientManager",
    "MultiToolsManager",
    "NullBillingBackend",
    "OfferResult",
    "PendingInput",
    "PreCompletionEvent",
    "PresetManager",
    "PresetReport",
    "RateConfig",
    "ReasoningOutput",
    "RefusalOutput",
    "RequestMetadata",
    "ResponseConfig",
    "ResponseItem",
    "ResponseLogProbs",
    "ResponseMetrics",
    "ResponseSafety",
    "ResponseStatus",
    "RevokeStatus",
    "SafetyRating",
    "ServerToolCallOutput",
    "ServerToolResultOutput",
    "StopMode",
    "StopResult",
    "SuspendEnum",
    "SuspendObjectStream",
    "TextContent",
    "TextOutput",
    "TokenLogprob",
    "TokenProbability",
    "ToolCall",
    "ToolCallOutput",
    "ToolContext",
    "ToolData",
    "ToolFunctionSchema",
    "ToolResult",
    "ToolsFallbackContext",
    "ToolsManager",
    "UniResponse",
    "UniResponseUsage",
    "UnknownOutput",
    "adapters",
    "agentic_call_completion",
    "call_completion",
    "create_agent",
    "debug_log",
    "filter_multimodal",
    "function_definition_from_pydantic",
    "get_config",
    "get_last_response",
    "load_amrita",
    "mcp",
    "minimal_init",
    "on_completion",
    "on_event",
    "on_precompletion",
    "on_tools",
    "set_config",
    "side_effect_import",
    "simple_tool",
    "text_generator",
    "tools_caller",
]
