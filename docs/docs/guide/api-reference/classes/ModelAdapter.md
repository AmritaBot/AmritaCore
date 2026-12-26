# ModelAdapter

`ModelAdapter` is a dataclass that serves as the base class for model protocol adapters in AmritaCore.

## Overview

The `ModelAdapter` class provides a unified interface for integrating different AI model providers (such as OpenAI, Anthropic, etc.) into the AmritaCore framework. Adapters handle the communication with external APIs, process responses, and convert them into a standardized format that the framework can use.

Adapters are automatically registered with the [`AdapterManager`](#adaptermanager) when defined, unless marked as abstract or explicitly disabled from registration.

> **Note**: The `ModelAdapter` base class has been moved from `amrita_core.protocol` to `amrita_core.base.adapter`. The `amrita_core.protocol` compatibility endpoint was removed in v0.10.x+; import from `amrita_core.base.adapter`.

## Class Definition

```python
from dataclasses import dataclass, field
from amrita_core.base.adapter import ModelAdapter
from amrita_core.types import ModelPreset
from amrita_core.config import AmritaConfig


@dataclass
class ModelAdapter:
    preset: ModelPreset
    config: AmritaConfig = field(default_factory=get_config)
    __override__: bool = False
```

## Attributes

### `preset`

- **Type**: [`ModelPreset`](ModelPreset.md)
- **Description**: The model preset configuration containing model name, API key, base URL, and other settings.

### `config`

- **Type**: [`AmritaConfig`](AmritaConfig.md)
- **Description**: Global configuration for the adapter, including timeout settings, retry policies, and token limits.
- **Default**: Obtained from `get_config()` function.

### `__override__`

- **Type**: `bool`
- **Description**: Whether to allow overriding existing adapters with the same protocol. Set to `True` to replace an already registered adapter.
- **Default**: `False`

### `features`

- **Type**: [`FeatureFlag`](#featureflag)
- **Description**: What this adapter can put on the wire. Declared as a `ClassVar`, so it is a capability flag on the class rather than a dataclass field on each instance. The gateway reads it before every request to decide whether a payload can go out as-is.
- **Default**: `FeatureFlag()` — every flag off

### `supports_agentic_call`

> **Deprecated since 1.4.** Read `features.agentic_call` instead. The field still
> works: an adapter that declares only `supports_agentic_call` has it translated
> into `features` at class creation, and the old attribute is kept in sync with
> the new one so third-party readers never see a stale value.

- **Type**: `bool`
- **Description**: Whether this adapter implements [`agentic_call_api()`](#agentic_call_api). Adapters that can stream text and tool calls out of one request set it to `True`.
- **Default**: `False`

## FeatureFlag

A frozen dataclass describing **wire-level** capability: whether a kind of
content may appear in a request sent to this protocol. It deliberately says
nothing about what the model understands — that cannot be determined reliably,
while the wire format can.

```python
from amrita_core.base.adapter import FeatureFlag, ModelAdapter


class MyAdapter(ModelAdapter):
    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=False,
    )
```

| Field                    | Meaning                                                       |
| ------------------------ | ------------------------------------------------------------- |
| `agentic_call`           | implements `agentic_call_api()` (text + tool calls, one request) |
| `input_multimodal`       | non-text blocks allowed in `user` / `system` content           |
| `tool_result_multimodal` | non-text blocks allowed in `tool` message content              |
| `fetch_models`           | implements `fetch_models()` (model catalogue)                 |
| `output_modalities` | Output types the protocol can carry, e.g. `frozenset({"text", "image"})`. Defaults to text only. |
| `output_multimodal` | Read-only property: `True` when `output_modalities` contains a non-text type. |

Assign the **whole object** on a subclass; the dataclass is frozen, so mutating
a field is not possible anyway.

What the gateway does with it, before every request:

- a **tool result** holding a block the protocol cannot carry raises
  `UnsupportedContentError` before anything is sent. The agent loop replaces the
  offending blocks with the error's `notice` on a copy of the payload and retries
  the round, so the model learns the media is missing and can ask the tool for
  text instead;
- a **`user` / `system`** message is degraded: the block becomes a text notice on
  a copy of the message (`<image omitted: the current adapter cannot carry it>`),
  with one warning per (protocol, payload kind).

Either path leaves stored history untouched, and the notice uses the same labels
as `ToolResult.text`.

Failures raised by an adapter method are normalized to `AdapterError` (or a
subclass) with the SDK exception kept on `.original`; see the
[adapters guide](../../extensions-integration/adapters.md#errors).

## Methods

### get*adapter_protocol() *(Abstract)\_

Get the protocol identifier(s) for this adapter.

This is an abstract static method that **must** be implemented by all concrete adapter subclasses. It returns the protocol name(s) that this adapter supports.

**Returns**: `str | tuple[str, ...]` - A single protocol string or a tuple of multiple protocol strings.

**Example**:

```python
class MyAdapter(ModelAdapter):
    @staticmethod
    def get_adapter_protocol() -> str:
        return "my-custom-protocol"


# Or support multiple protocols
class MultiProtocolAdapter(ModelAdapter):
    @staticmethod
    def get_adapter_protocol() -> tuple[str, str]:
        return ("openai", "azure-openai")
```

### get_type()

Get the adapter type indicating its primary functionality.

**Returns**: `ADAPTER_TYPE | tuple[ADAPTER_TYPE, ...]` - The adapter type, which can be:

- `"text-gen"`: Text generation/completion (default)
- `"embed"`: Embedding vector generation
- `"rerank"`: Reranking (planned for future)

**Default**: `"text-gen"`

**Example**:

```python
class EmbeddingAdapter(ModelAdapter):
    @staticmethod
    def get_type() -> str:
        return "embed"
```

### call_api()

Call the model API to generate text completions.

This method should be overridden to implement the actual API call logic for text generation. It yields response chunks as they arrive, supporting both streaming and non-streaming modes.

**Parameters**:

- `messages` (`Iterable`): List of messages to send to the model
- `**kwargs`: Additional keyword arguments

**Returns**: `AsyncGenerator[COMPLETION_RETURNING, None]` - An async generator yielding:

- `str`: Text chunks (in streaming mode)
- `MessageContent`: Custom message content objects
- `UniResponse`: Final response with complete content and usage information

**Raises**: `NotImplementedError` - If not implemented by subclass

**Example**:

```python
async def call_api(self, messages: Iterable, **kwargs):
    # Implement your API call logic
    async for chunk in self._stream_response(messages):
        yield chunk

    # Yield final response
    yield UniResponse(content=full_response, tool_calls=None, usage=usage_info)
```

### agentic_call_api()

Call the model once and get back both streamed text and structured tool calls.

[`call_api()`](#call_api) streams text only, and [`call_tools()`](#call_tools) returns tool calls without streaming, so neither can drive an agent loop that has to show output while still accepting another tool round. This method does both in a single request: text deltas are yielded as they arrive, and the trailing `UniResponse` carries the assembled `tool_calls`. An empty `tool_calls` means the model produced the final answer instead of another tool round.

This is an **optional capability**. The base implementation raises `NotImplementedError` and callers fall back to the legacy `call_api()` + `call_tools()` pair. An adapter that implements it must also declare it in `features`:

```python
features = FeatureFlag(agentic_call=True, ...)
```

`supports_agentic_call = True` still works (it is translated at class creation),
but it is deprecated since 1.4.

**Parameters**:

- `messages` (`Iterable`): List of messages to send to the model
- `tools` (`list[ToolFunctionSchema] | None`): Tool definitions to expose; `None` or empty means a plain text turn
- `tool_choice` (`ToolChoice | None`): How the provider should select tools
- `**kwargs`: Additional keyword arguments forwarded to the provider

**Returns**: `AsyncGenerator[COMPLETION_RETURNING, None]` - Same shape as [`call_api()`](#call_api), except the final `UniResponse` may also carry `tool_calls`.

**Raises**: `NotImplementedError` - If the adapter does not implement it

**Example**:

```python
final = None
async for chunk in adapter.agentic_call_api(messages, tools=tools, tool_choice="auto"):
    if isinstance(chunk, UniResponse):
        final = chunk
    else:
        print(chunk, end="")

if final.tool_calls:
    ...  # run another tool round
```

> **Note**: Tool-call arguments arrive as fragments while streaming. The built-in adapters accumulate them by `index` and emit one complete `ToolCall` per call, so callers never see a half-built call.

### call_tools()

Execute tool calls using the model's function calling capability.

This method sends messages to the model with available tools and retrieves the model's tool call decisions.

**Parameters**:

- `messages` (`Iterable`): List of messages to send to the model
- `tools` (`list[ToolFunctionSchema]`): List of available tool schemas
- `tool_choice` (`ToolChoice` | `None`, optional): How the model should select tools. Defaults to `None` (auto selection).

**Returns**: `UniResponse[None, list[ToolCall] | None]` - Response containing the model's tool call decisions.

**Raises**: `NotImplementedError` - If not implemented by subclass

**Example**:

```python
async def call_tools(self, messages, tools, tool_choice=None):
    # Call model with tools
    response = await self.client.chat.completions.create(
        model=self.preset.model,
        messages=messages,
        tools=tools,
        tool_choice=tool_choice or "auto",
    )

    # Extract tool calls
    tool_calls = [
        ToolCall.model_validate(tc) for tc in response.choices[0].message.tool_calls
    ]

    return UniResponse(tool_calls=tool_calls, content=None)
```

### call_embed()

Generate embedding vectors for input texts.

This method should be overridden by embedding adapters to implement embedding generation logic.

**Parameters**:

- `texts` (`Iterable[str]`): List of texts to generate embeddings for
- `**kwargs`: Additional keyword arguments

**Returns**: `Sequence[EmbeddingChunk]` - Sequence of embedding chunks, each containing an embedding vector and its original index.

**Raises**: `NotImplementedError` - If not implemented by subclass

**Example**:

```python
async def call_embed(self, texts: Iterable[str], **kwargs):
    embeddings = []
    for idx, text in enumerate(texts):
        # Generate embedding vector
        vector = await self._generate_embedding(text)
        embeddings.append(EmbeddingChunk(embedding=vector, index=idx))
    return embeddings
```

### fetch*models() \*(Classmethod)\_

List the models the protocol exposes for a preset.

**Signature**: `async fetch_models(preset: ModelPreset) -> list[ModelInfo]`

It is a class method and takes only the preset: the endpoint and credentials
already live there, and no conversation state is involved.

**Returns**: `list[ModelInfo]` — `id` is always present; `name`, `owned_by`,
`context_window`, `max_output_tokens` and the input/output modalities are filled
in when the provider reports them. Anything else the provider sends is kept
(`extra="allow"`).

Adapters that do not declare `features.fetch_models` raise `NotImplementedError`,
so callers can feature-detect before asking. Provider failures surface as
`AdapterError` — a provider without a model endpoint (DeepSeek's Anthropic
surface, for example) raises `AdapterRequestError` with the 404 on `.original`.

### protocol _(Property)_

Get the model protocol adapter identifier.

**Returns**: `str | tuple[str, ...]` - The protocol identifier(s) from `get_adapter_protocol()`.

## Automatic Registration

Adapters are automatically registered with the [`AdapterManager`](#adaptermanager) when the class is defined, unless:

1. The class has `__abstract__ = True` attribute
2. The class has `__no_register__ = True` attribute

**Example**:

```python
# This adapter will be automatically registered
class MyAdapter(ModelAdapter):
    @staticmethod
    def get_adapter_protocol() -> str:
        return "my-protocol"


# This adapter will NOT be automatically registered
class AbstractBaseAdapter(ModelAdapter):
    __abstract__ = True

    @staticmethod
    def get_adapter_protocol() -> str:
        return "abstract"
```

## Built-in Adapters

AmritaCore provides several built-in adapters:

### OpenAIAdapter

- **Protocols**: `"openai"`, `"__main__"`
- **Location**: `amrita_core.adapters.openai.OpenAIAdapter`
- **Features**:
  - Supports both streaming and non-streaming modes
  - Implements tool calling via OpenAI's function calling API
  - Compatible with any OpenAI-compatible API endpoint

### OpenAIResponsesAdapter

- **Protocols**: `"openai-responses"`
- **Location**: `amrita_core.adapters.openai_responses.OpenAIResponsesAdapter`
- **Features**:
  - Stateless: each request sends the whole conversation as `input`, `store` is
    pinned to `False`, and `previous_response_id` is never used
  - Tool results may carry `input_image` / `input_file` parts, so
    `tool_result_multimodal=True`
  - Streams `output_text` deltas while assembling separate `function_call` items

### AnthropicAdapter

- **Protocols**: `"anthropic"`, `"claude"`
- **Location**: `amrita_core.adapters.anthropic.AnthropicAdapter`
- **Features**:
  - Supports streaming responses
  - Full tool calling support via Anthropic's tool use API
  - Optimized for Claude models with proper message format handling

## Creating Custom Adapters

To create a custom adapter:

1. Inherit from `ModelAdapter`
2. Implement `get_adapter_protocol()` (required)
3. Override `call_api()` for text generation
4. Optionally override `call_tools()` for tool calling
5. Optionally override `call_embed()` for embedding generation
6. Optionally override `get_type()` if not a text-generation adapter

**Complete Example**:

```python
from collections.abc import AsyncGenerator, Iterable
from amrita_core.base.adapter import ModelAdapter, COMPLETION_RETURNING
from amrita_core.types import ModelPreset, UniResponse, UniResponseUsage


class CustomAdapter(ModelAdapter):
    """Custom model adapter example"""

    @staticmethod
    def get_adapter_protocol() -> str:
        return "custom-api"

    async def call_api(
        self, messages: Iterable, **kwargs
    ) -> AsyncGenerator[COMPLETION_RETURNING, None]:
        # Your custom API logic here
        response_text = ""

        # Process messages and call your API
        async for chunk in self._fetch_chunks(messages):
            response_text += chunk
            yield chunk

        # Return final response
        yield UniResponse(
            content=response_text,
            usage=UniResponseUsage(
                prompt_tokens=100, completion_tokens=50, total_tokens=150
            ),
        )
```

## Related Components

- [`AdapterManager`](#adaptermanager): Manages adapter registration and retrieval
- [`ModelPreset`](ModelPreset.md): Configuration preset for adapters
- [`AmritaConfig`](AmritaConfig.md): Global configuration used by adapters
- `UniResponse`: Standardized response format
- [`EmbeddingChunk`](EmbeddingChunk.md): Embedding result structure
- `ToolCall`: Tool call representation
- [`OpenAIAdapter`](#built-in-adapters): Built-in OpenAI adapter implementation
- [`AnthropicAdapter`](#built-in-adapters): Built-in Anthropic adapter implementation

## AdapterManager

The `AdapterManager` class manages the registration and retrieval of model adapters.

### Method

#### get_adapters()

Get all registered adapters.

**Returns**: `dict[str, type[ModelAdapter]]` - Dictionary mapping protocol names to adapter classes.

#### safe_get_adapter(protocol)

Safely get an adapter by protocol name.

**Parameters**:

- `protocol` (`str`): The protocol identifier

**Returns**: `type[ModelAdapter] | None` - The adapter class if found, `None` otherwise.

#### get_adapter(protocol)

Get an adapter by protocol name.

**Parameters**:

- `protocol` (`str`): The protocol identifier

**Returns**: `type[ModelAdapter]` - The adapter class.

**Raises**: `ValueError` - If no adapter is found for the given protocol.

#### register_adapter(adapter)

Register an adapter class.

**Parameters**:

- `adapter` (`type[ModelAdapter]`): The adapter class to register.

**Raises**:

- `ValueError` - If an adapter with the same protocol is already registered and `__override__` is `False`.
- `TypeError` - If protocol is not a string or tuple of strings.

#### clear()

Clear all registered adapter classes.
