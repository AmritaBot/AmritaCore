# 模型适配器

适配器把供应商专属 API 规范化为统一接口（`amrita_core.base.adapter` 中的
`ModelAdapter`）。

> **适配器 + 供应商**：连接由**适配器**（说哪种*协议*、即线上格式）与**供应商**
> （连到哪个*端点和模型*、即 `base_url` + `model`）共同决定。适配器并非厂商
> 特化：同一个 OpenAI 兼容适配器同时服务 OpenAI、DeepSeek、Azure 或任意
> 本地服务——只需改 `base_url`/`model`。

## 内置适配器

### OpenAIAdapter

服务任意 OpenAI 兼容端点。注册协议：`"openai"`、`"__main__"`（`ModelPreset`
的默认协议）。

```python
agent = create_agent(
    base_url="https://api.deepseek.com",  # 任意 OpenAI 兼容端点
    api_key=os.environ["API_KEY"],
    model="deepseek-chat",
)
```

`create_agent()` 总是构造默认协议（`"__main__"` -> OpenAIAdapter）的 preset，
所以 OpenAI 兼容端点零协议配置即可使用——DeepSeek、Azure 等**不是**独立
协议，只是不同的 `base_url`/`model` 取值。

**供应商专属请求追踪**：适配器从 `x-request-id`（OpenAI）、
`x-ds-trace-id` / `eo-log-uuid`（DeepSeek）读取请求 id——空响应警告会带上
该 id，方便你在供应商日志中定位失败调用。

### OpenAIResponsesAdapter

说 OpenAI **Responses** API（`/v1/responses`）。注册协议：`"openai-responses"`。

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

与 Chat Completions 有两处线上格式不同，这也是它存在的理由：

- 工具返回是一条 `function_call_output`，其 `output` 可以是
  `input_text` / `input_image` / `input_file` 组成的列表，因此该适配器声明
  `tool_result_multimodal=True`——截图以图片形态送到模型，而不是占位符；
- 工具调用是独立的 `function_call` 条目，不再挂在 assistant 消息的字段上；
  文本以 `output_text` 块返回。

该适配器是**无状态**的：每次请求都把完整对话放在 `input` 里，`store` 固定为
`False`，从不使用 `previous_response_id`。续接对话不依赖服务端任何状态，因此
重试、preset 回退或进程重启的行为完全一致。

reasoning item 会被回传：一轮产生推理时，适配器把 item 的 id 与加密内容存进
`reasoning_signature`，下次请求原样带回——Responses API 对有工具调用的后续请求
有此要求。

### AnthropicAdapter

注册协议：`"anthropic"`、`"claude"`。

`create_agent()` **没有** `protocol` 参数——要选择非默认适配器，需构造带
目标 `protocol` 的 `ModelPreset` 并传给 `AgentRuntime`：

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

支持工具调用与**扩展思考**（`ThinkingConfig`），包括思考增量流式与签名
往返。

> 缺少 `anthropic` SDK 时，适配器记录 info 并跳过注册——不会导入报错。

## Thinking 模式与 `reasoning_content`

支持思考的模型（DeepSeek thinking、Claude extended thinking）在答案之外
返回推理。AmritaCore 把它存在 `Message.reasoning_content` 中，并在后续请求
**原样回传**——DeepSeek 要求如此（否则 HTTP 400），Claude 需要签名往返。
思考过滤器（`thinking_config.content_mode`）只为*请求负载*剥离它，
不改动活动消息对象。

思考是否开启由供应商默认决定：字段缺省表示「沿用默认」，因此关闭必须显式传值。
设置 `ThinkingConfig(thinking_type="disabled")` 后，适配器会发送
`thinking: {"type": "disabled"}`（Chat Completions、Anthropic）或
`reasoning: {"effort": "none"}`（Responses）。

## 编写自定义适配器

继承 `ModelAdapter`；它会**自动注册**（`__init_subclass__` ->
`AdapterManager().register_adapter(cls)`）：

```python
from amrita_core.base.adapter import FeatureFlag, ModelAdapter


class MyAdapter(ModelAdapter):
    # 声明这个协议能往 wire 上放什么。不声明 = 什么都带不了。
    features = FeatureFlag(
        input_multimodal=True,  # 非 tool 消息里可以有图片块
        tool_result_multimodal=False,  # tool 消息只收文本
    )

    # 声明此适配器服务的协议。
    @staticmethod
    def get_adapter_protocol() -> str | tuple[str, ...]:
        return "my-provider"

    async def call_api(self, messages, **kwargs):
        # 先产出增量，最后产出一个完整的 UniResponse。
        ...

    async def call_tools(self, messages, tools, tool_choice=None, **kwargs):
        # 工具调用；返回 UniResponse[str | None, list[ToolCall] | None]。
        ...

    async def agentic_call_api(self, messages, tools=None, tool_choice=None, **kwargs):
        # 可选：一次请求同时流出文本与工具调用。
        # 实现了就把 features.agentic_call 置 True。
        ...

    async def call_embed(self, texts, **kwargs):
        # 嵌入；返回 Sequence[EmbeddingChunk]。
        ...
```

然后直接使用——无需显式注册调用：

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

在类上设 `__override__ = True` 可替换同协议已注册的适配器。

### 能力声明：`FeatureFlag`

`features` 是一个 frozen dataclass，描述**协议**（不是模型）能承载什么。网关在
每次请求前读它，决定这一轮的载荷要原样发、降级，还是直接拒发。布尔开关默认关闭，输出默认为纯文本。

| 字段                     | 含义 |
| ------------------------ | --------------------------------------------------------- |
| `agentic_call`           | 实现了 `agentic_call_api()`，一次请求同时流出文本与工具调用 |
| `input_multimodal`       | 非文本块可以出现在非 `tool` 消息里（`user` / `system` / `assistant`） |
| `tool_result_multimodal` | 非文本块可以出现在 `tool` 消息内容里（工具返回）           |
| `fetch_models`           | 实现了 `fetch_models()`，能列出端点上的模型                |
| `output_modalities` | 协议能返回的类型，例如 `frozenset({"text", "image"})`。默认仅含 `"text"`。 |
| `output_multimodal` | 只读属性，`output_modalities` 包含非文本类型时为 `True`。 |

它是 frozen 的，所以子类请**整个对象**赋值，别试图改单个字段：

```python
class MyAdapter(ModelAdapter):
    features = FeatureFlag(
        agentic_call=True,
        input_multimodal=True,
        tool_result_multimodal=True,
        fetch_models=True,
    )
```

标记描述的是 wire，不是模型能力。某个模型看不看得懂图片无法可靠判定，某段块能不能
放进请求里则可以——只声明后者。

**旧字段 `supports_agentic_call`** 自 1.4 起弃用，但没移除。只写了这个布尔量的第三
方适配器会在类创建时被翻译成 `features.agentic_call`，且新旧两个属性保持同步。翻
译只动这一位：继承来的多模态声明原样保留，不会被重置成默认值。

### `agentic_call_api()`：一次请求，文本与工具调用并行

`call_api()` 只流式出文本，`call_tools()` 只返回工具调用，两者拼起来时一轮对话要
发两次请求。`agentic_call_api()` 是第三条路：文本分片边到边发，末尾那个
`UniResponse` 同时带上聚合好的 `tool_calls`——为空表示模型已经给了终答，不用再进
下一轮工具调用。

它是**可选能力**：基类实现直接抛 `NotImplementedError`，而网关
（`agentic_call_completion`）会把该异常原样上抛，**不会**自动改走
`call_api()` + `call_tools()`。要老路得由调用方自己判断 `features.agentic_call`
再改调那对方法——内置 ReAct 策略就是这么做的，它只在 preset 开了原生思考**且**
协议适配器声明了 `agentic_call` 时才走 agentic 路径，其余情况直接走老路。

实现它的适配器必须在 `features` 里声明 `agentic_call=True`，否则网关会在发请求
之前就拒绝走这条路径。

### 两个覆盖注册的开关

`__init_subclass__` 会自动注册每个 `ModelAdapter` 子类。不想注册时在类上标：

- `__abstract__ = True`——写基类或中间模板时用。注意这个标记是**继承**的：具体
  子类要显式写 `__abstract__ = False` 才会被注册，否则只会继承到 `True` 然后
  悄悄跳过注册，最后表现为「协议查不到适配器」；
- `__no_register__ = True`——只是不想被动注册，类本身仍可手动注册。

### `get_type()`：文本生成还是嵌入

网关在发请求前会检查类型：`call_completion` 与 `agentic_call_completion` 要求
`"text-gen"`，`call_embedding` 要求 `"embed"`，不符就抛 `ValueError`。默认是
`"text-gen"`，只做嵌入的适配器要自己覆写：

```python
@staticmethod
def get_type() -> str | tuple[str, ...]:
    return "embed"
```

**契约清单**：

- 流式：先产出 `str` / `MessageContent` 增量，最后产出一个完整的 [UniResponse](../api-reference/classes/UniResponse.md)。图文混排时按原顺序填充 `output_items`。
- 推理增量要以 `MessageWithMetadata(content=..., metadata=MessageMetadataPayload(
  type="reasoning_chunk", ...))` 单独产出，调用方才能边到边显示；末尾的
  `UniResponse` 再带上聚合好的 `reasoning_content`
- 对 thinking 供应商在 assistant 消息上同时返回 `reasoning_signature`，
  下一轮原样带回（Claude 要求签名往返）
- 实现 `agentic_call_api()` 时，末尾 chunk 要携带聚合好的 `tool_calls`
- 供应商发送追踪 id 时暴露 `metadata.original_request_id`
- 声明了 `input_multimodal` / `tool_result_multimodal` 的，载荷里就别把块再转成
  文本——网关已经按你的声明放行了

## 能力声明如何影响载荷

网关（`call_completion` / `tools_caller` / `agentic_call_completion`）在每次请求
前读目标适配器的 `features`，两类内容两条路：

- **工具返回**里的非文本块，若 `tool_result_multimodal` 为假，请求**根本不会发出
  去**，而是抛 `UnsupportedContentError`。agent 循环接住它，在载荷的副本上把这些
  块换成该异常的 `notice` 重试这一轮，模型因此知道媒体为什么不在，可以改让工具返
  回文本或换个工具。把图片换成「已省略」照常发送，等于让模型对着一份没收到的东西
  作答。
- **非 `tool` 消息**（`user` / `system` / `assistant`）里的非文本块仍然降级：换成
  文本说明写在副本上，每个 (协议, 载荷种类) 记一条 warning。输入已经发生，为它
  中断整轮没好处。

两条路都不动存储侧历史，所以中途换到更强的适配器时原始块还在。preset 回退每次尝
试都会重新协商，因为换过的 preset 可能说另一种协议。

自己拼载荷时（自定义策略、回放、测试），可以用
`filter_multimodal(context, adapter)`（`from amrita_core import filter_multimodal`）
套用同样的判定：`tool` 结果看 `tool_result_multimodal`，其余消息看
`input_multimodal`。但它和网关**并不等价**，两点要注意：

- 它只会把带不了的块换成 `TextContent` 占位符，**不会**像网关那样对工具返回抛
  `UnsupportedContentError`。用它就等于自己认下「模型对着占位符作答」这个后果。
- 适配器两项都声明时它把传入的列表**原样返回**，不做拷贝。函数本身不改动消息对象，
  但如果你打算就着返回值原地增删，先 `list(...)` 复制一份。

要跟网关完全一致的行为，直接走 `call_completion` / `tools_caller`，别自己拼。

细节与内置适配器的声明表见[工具返回](../concepts/tool.md#并非每个适配器都能携带每种块)。

## 列出模型

`fetch_models(preset)` 是适配器上的类方法，模型选择器不用构造实例就能直接问端点。
基类默认抛 `NotImplementedError`，所以调用前先看 `features.fetch_models`：

```python
models = await OpenAIAdapter.fetch_models(preset)
for model in models:
    print(model.id, model.name, model.context_window, model.input_modalities)
```

`OpenAIAdapter` 与 `OpenAIResponsesAdapter` 读 `GET /models`；
`AnthropicAdapter` 读 `GET /v1/models`。兼容端点未必实现了该路由，失败会以
`AdapterRequestError` 抛出而不是 `NotImplementedError`——前者是端点不认，后者是
适配器没写。

## 异常

适配器方法不会把 SDK 异常原样漏出去。所有失败都以
`amrita_core.exceptions.AdapterError` 或其子类抛出：

| 类型                       | 含义                             |
| -------------------------- | -------------------------------- |
| `AdapterAuthError`         | 凭据缺失、无效或权限不足         |
| `AdapterRateLimitError`    | 被供应商限流                     |
| `AdapterTimeoutError`      | 超过 `llm_timeout`               |
| `AdapterConnectionError`   | 连不上供应商（DNS、TLS、socket） |
| `AdapterRequestError`      | 供应商拒收请求（4xx/5xx）        |
| `AdapterResponseError`     | 响应无法解析                     |
| `UnsupportedContentError`  | 载荷含该协议无法承载的内容块     |

原始 SDK 异常保留在 `.original`，HTTP 状态码在 `.status_code`，消息前缀带适配器名。
第三方适配器给方法加上 `normalize_adapter_errors("<名字>")` 就能获得同样行为，
协程与异步生成器都支持。

`UnsupportedContentError` 在请求发出**之前**抛出，也不会被当成传输失败重试，
详见[工具返回](../concepts/tool.md#并非每个适配器都能携带每种块)。
