# Model Adapters

Adapters normalize provider-specific APIs into one interface
(`ModelAdapter` in `amrita_core.base.adapter`).

> **Adapter + Provider**: the connection is decided jointly by the **adapter**
> (which _protocol_ — the wire format — is spoken) and the **provider** (which
> _endpoint and model_ — `base_url` + `model` — is reached). An adapter is not
> vendor-specific: the same OpenAI-compatible adapter serves OpenAI, DeepSeek,
> Azure, or any local server; only `base_url`/`model` change.

## Built-in Adapters

### OpenAIAdapter

Serves any OpenAI-compatible endpoint. Registered protocols: `"openai"`,
`"__main__"` (the default `ModelPreset` protocol).

```python
agent = create_agent(
    base_url="https://api.deepseek.com",  # any OpenAI-compatible endpoint
    api_key=os.environ["API_KEY"],
    model="deepseek-chat",
)
```

`create_agent()` always builds a preset with the default protocol
(`"__main__"` -> OpenAIAdapter), so an OpenAI-compatible endpoint works with
zero protocol configuration — DeepSeek, Azure and friends are not separate
protocols, just different `base_url`/`model` values.

**Provider-specific request tracing**: the adapter reads request ids from
`x-request-id` (OpenAI), `x-ds-trace-id` / `eo-log-uuid` (DeepSeek) — the id
surfaces on empty-response warnings so you can trace a failed call in provider
logs.

### OpenAIResponsesAdapter

Speaks the OpenAI **Responses** API (`/v1/responses`). Registered protocol:
`"openai-responses"`.

```python
preset = ModelPreset(
    name="responses",
    protocol="openai-responses",
    base_url="https://api.openai.com/v1",
    api_key=os.environ["OPENAI_API_KEY"],
    model="gpt-5",
    config=ModelConfig(),
)
```

Two wire shapes differ from Chat Completions, and they are why this adapter
exists:

- a tool result is a `function_call_output` item whose `output` may be a list of
  `input_text` / `input_image` / `input_file` parts, so the adapter declares
  `tool_result_multimodal=True` — a screenshot reaches the model as an image
  instead of a placeholder;
- tool calls are separate `function_call` items rather than fields on an
  assistant message, and text comes back as `output_text` parts.

The adapter is **stateless**: each request sends the whole conversation as
`input`, `store` is pinned to `False`, and `previous_response_id` is never used.
Nothing server-side is needed to continue a conversation, so a retry, a preset
fallback or a process restart all behave the same way.

Reasoning items are replayed. When a turn produces reasoning, the adapter keeps
the items' ids and encrypted content on `reasoning_signature` and sends them back
on the next request, which the Responses API requires for tool-calling
follow-ups.

### AnthropicAdapter

Registered protocols: `"anthropic"`, `"claude"`.

`create_agent()` has no `protocol` parameter — to select a non-default
adapter, build a `ModelPreset` with the desired `protocol` and pass it to
`AgentRuntime`:

```python
from amrita_core.agent.functions import AgentRuntime
from amrita_core.config import AmritaConfig
from amrita_core.types import Message, ModelConfig, ModelPreset

preset = ModelPreset(
    name="anthropic-default",
    protocol="anthropic",
    base_url="https://api.anthropic.com",
    api_key=os.environ["ANTHROPIC_API_KEY"],
    model="claude-sonnet-4-5",
    config=ModelConfig(),
)
agent = AgentRuntime(
    config=AmritaConfig(),
    preset=preset,
    train=Message(content="You are a helpful assistant.", role="system"),
)
```

Supports tool calling and **extended thinking** (`ThinkingConfig`), including
thinking-delta streaming and signature round-tripping.

> If the `anthropic` SDK is missing, the adapter logs an info and skips
> registration — no import errors.

## Thinking Mode and `reasoning_content`

Thinking-capable models (DeepSeek thinking, Claude extended thinking) return
reasoning alongside the answer. AmritaCore stores it in
`Message.reasoning_content` and **passes it back verbatim** on subsequent
requests — required by DeepSeek (HTTP 400 otherwise) and by Claude's signature
round-trip. The thinking filter (`thinking_config.content_mode`) strips it for
the _request payload_ without mutating the live message objects.

Thinking is provider-defaulted: an absent field means "keep the default", so
turning it off requires an explicit value. `ThinkingConfig(thinking_type="disabled")`
makes the adapters send `thinking: {"type": "disabled"}` (Chat Completions,
Anthropic) or `reasoning: {"effort": "none"}` (Responses).

## Writing a Custom Adapter

Subclass `ModelAdapter`; it **registers itself automatically**
(`__init_subclass__` -> `AdapterManager().register_adapter(cls)`):

```python
from amrita_core.base.adapter import FeatureFlag, ModelAdapter


class MyAdapter(ModelAdapter):
    # Declare what this protocol can put on the wire. Unset means "nothing".
    features = FeatureFlag(
        input_multimodal=True,  # images may appear in non-tool messages
        tool_result_multimodal=False,  # tool messages carry text only
    )

    # Declare which protocol(s) this adapter serves.
    @staticmethod
    def get_adapter_protocol() -> str | tuple[str, ...]:
        return "my-provider"

    async def call_api(self, messages, **kwargs):
        # Yield deltas, then one final UniResponse.
        ...

    async def call_tools(self, messages, tools, tool_choice=None, **kwargs):
        # Tool-calling completion; return UniResponse[str | None, list[ToolCall] | None].
        ...

    async def agentic_call_api(self, messages, tools=None, tool_choice=None, **kwargs):
        # Optional: stream text and tool calls from a single request.
        # Implementing it means setting features.agentic_call = True.
        ...

    async def call_embed(self, texts, **kwargs):
        # Embeddings; return Sequence[EmbeddingChunk].
        ...
```

Then use it — no explicit registration call needed:

```python
from amrita_core.agent.functions import AgentRuntime
from amrita_core.config import AmritaConfig
from amrita_core.types import Message, ModelConfig, ModelPreset

preset = ModelPreset(
    name="my-provider-default",
    protocol="my-provider",
    base_url="https://my-provider.example.com",
    api_key=...,
    model="my-model",
    config=ModelConfig(),
)
agent = AgentRuntime(
    config=AmritaConfig(),
    preset=preset,
    train=Message(content="You are a helpful assistant.", role="system"),
)
```

Set `__override__ = True` on the class to replace an already-registered
adapter for the same protocol.

### Capability declarations: `FeatureFlag`

`features` is a frozen dataclass describing what the **protocol** — not the model —
can carry. The gateway reads it before every request and decides whether this
turn's payload goes out untouched, gets degraded, or is refused outright.
Boolean flags default to `False`; output defaults to text only.

| Field                    | Meaning |
| ------------------------ | ---------------------------------------------------------------- |
| `agentic_call`           | `agentic_call_api()` is implemented (text and tool calls, one request) |
| `input_multimodal`       | non-text blocks may appear in non-tool messages (`user` / `system` / `assistant`) |
| `tool_result_multimodal` | non-text blocks may appear in `tool` content (tool results)      |
| `fetch_models`           | `fetch_models()` is implemented (model catalogue)                |
| `output_modalities` | Output types the protocol can carry, e.g. `frozenset({"text", "image"})`. Defaults to text only. |
| `output_multimodal` | Read-only property: `True` when `output_modalities` contains a non-text type. |

It is frozen, so assign the **whole object** in a subclass rather than mutating a
field:

```python
class MyAdapter(ModelAdapter):
    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=True,
        fetch_models=True,
    )
```

The flags describe the wire, not the model. Whether a given model understands an
image cannot be decided reliably; whether a block may appear in the request can.

**The legacy `supports_agentic_call`** field is deprecated since 1.4 but still
works: a third-party adapter that only sets that boolean gets it translated into
`features.agentic_call` at class creation, and the two attributes stay in sync.
The translation touches that one bit only — inherited multimodal declarations are
copied over, not reset to the default.

### `agentic_call_api()`: text and tool calls in one request

`call_api()` streams text only, and `call_tools()` returns tool calls without
streaming, so driving an agent loop out of them costs two requests per round.
`agentic_call_api()` is the third path: text fragments go out as they arrive, and
the trailing `UniResponse` carries the assembled `tool_calls` — empty means the
model gave a final answer instead of asking for another tool round.

It is **optional**: the base class raises `NotImplementedError`, and the gateway
(`agentic_call_completion`) propagates that error — it does **not** silently fall
back to `call_api()` + `call_tools()`. Falling back is the caller's decision: read
`features.agentic_call` first and call that pair yourself. The built-in ReAct
strategy does exactly that, taking the agentic path only when the preset enables
native thinking **and** the protocol adapter declares `agentic_call`; everything
else keeps the legacy route.

An adapter that implements `agentic_call_api()` must declare `agentic_call=True`,
otherwise the gateway refuses the path before any request is sent.

### Two switches that skip registration

`__init_subclass__` registers every `ModelAdapter` subclass automatically. To opt
out, mark the class:

- `__abstract__ = True` — for base classes and intermediate templates. Note the
  marker is **inherited**: a concrete subclass has to set `__abstract__ = False`
  explicitly, otherwise it inherits `True`, quietly skips registration, and the
  only symptom is "no adapter found for protocol";
- `__no_register__ = True` — you just do not want the implicit registration; the
  class can still be registered by hand.

### `get_type()`: text generation or embeddings

The gateway checks the type before sending: `call_completion` and
`agentic_call_completion` require `"text-gen"`, `call_embedding` requires
`"embed"`, and a mismatch raises `ValueError`. The default is `"text-gen"`, so an
embedding-only adapter overrides it:

```python
@staticmethod
def get_type() -> str | tuple[str, ...]:
    return "embed"
```

**Contract checklist**:

- Streaming: yield `str` / `MessageContent` deltas, then one final [UniResponse](../api-reference/classes/UniResponse.md). Preserve mixed text and images in `output_items` order.
- Reasoning deltas go out as `MessageWithMetadata(content=...,
  metadata=MessageMetadataPayload(type="reasoning_chunk", ...))` so consumers see
  them live; the trailing `UniResponse` then carries the assembled
  `reasoning_content`
- For thinking providers also return `reasoning_signature` on assistant messages
  and send it back next round (Claude requires the signature round-trip)
- When implementing `agentic_call_api()`, make the trailing chunk carry the
  assembled `tool_calls`
- Expose `metadata.original_request_id` when the provider sends a trace id
- If you declared `input_multimodal` / `tool_result_multimodal`, stop flattening
  blocks into text yourself — the gateway already lets them through

## How declarations shape the payload

The gateway (`call_completion` / `tools_caller` / `agentic_call_completion`)
reads the target adapter's `features` before every request, and non-text content
takes one of two paths:

- **Non-text blocks in a tool result** with `tool_result_multimodal` off mean the
  request is **never sent**: `UnsupportedContentError` is raised instead. The
  agent loop catches it, replaces those blocks with the error's `notice` on a
  copy of the payload, and retries the round, so the model learns why the media
  is missing and can return text or pick another tool. Sending the image as
  "omitted" would let the model answer about something it never received.
- **Non-text blocks in non-`tool` messages** (`user` / `system` / `assistant`)
  are still degraded: replaced by a text note on a copy, with one warning per
  (protocol, payload kind). The input already happened; aborting the turn helps
  nobody.

Neither path mutates stored history, so the original blocks are still there if you
later move to a stronger adapter. Preset fallback re-negotiates on every attempt,
since the replacement preset may speak another protocol.

When you build a payload yourself (custom strategies, replay, tests),
`filter_multimodal(context, adapter)` (import it as
`from amrita_core import filter_multimodal`) applies the same judgement: a `tool`
result is judged by `tool_result_multimodal`, every other message by
`input_multimodal`. It is **not** equivalent to the gateway, in two ways:

- It replaces untransportable blocks with a `TextContent` placeholder and does
  **not** raise `UnsupportedContentError` for tool results the way the gateway
  does. Using it means accepting that the model answers about a placeholder.
- When the adapter declares both multimodal flags it returns the input list
  **as is**, without copying. The function never mutates the message objects, but
  if you plan to add or remove items in place, `list(...)` it first.

For behaviour identical to the gateway, go through `call_completion` /
`tools_caller` instead of assembling the payload yourself.

Details and the built-in declaration table live in
[tool results](../concepts/tool.md#not-every-adapter-can-carry-every-block).

## Listing Models

`fetch_models(preset)` is a class method, so a model picker can ask the endpoint
directly without building an instance. The base class raises
`NotImplementedError`, so check `features.fetch_models` before calling:

```python
models = await OpenAIAdapter.fetch_models(preset)
for model in models:
    print(model.id, model.name, model.context_window, model.input_modalities)
```

`OpenAIAdapter` and `OpenAIResponsesAdapter` read `GET /models`;
`AnthropicAdapter` reads `GET /v1/models`. A compatible endpoint may not
implement the route; that failure surfaces as `AdapterRequestError`, not
`NotImplementedError` — the former means the endpoint refuses, the latter that the
adapter never implemented it.

## Errors

Adapter methods never leak an SDK exception. Every failure is raised as
`amrita_core.exceptions.AdapterError`, or a subclass that names the cause:

| Type                    | Meaning                                             |
| ----------------------- | --------------------------------------------------- |
| `AdapterAuthError`      | credentials missing, invalid or lacking permission  |
| `AdapterRateLimitError` | provider throttled the request                      |
| `AdapterTimeoutError`   | request exceeded `llm_timeout`                      |
| `AdapterConnectionError`| provider unreachable (DNS, TLS, socket)             |
| `AdapterRequestError`   | provider rejected the request (4xx/5xx)             |
| `AdapterResponseError`  | response the adapter cannot interpret               |
| `UnsupportedContentError` | payload carries blocks this protocol cannot hold  |

The untouched SDK exception stays reachable on `.original`, the HTTP status on
`.status_code`, and the message is prefixed with the adapter name. Third-party
adapters can get the same behaviour by decorating their methods with
`normalize_adapter_errors("<name>")`; it handles coroutines and async generators.

`UnsupportedContentError` is raised **before** a request is sent and is never
retried as a transport failure — see [tool results](../concepts/tool.md#not-every-adapter-can-carry-every-block).
