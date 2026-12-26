# UniResponse

`UniResponse` 对应**一次模型请求**，不是整个 Agent 回合。回合结束后可以读取 `chat.response`（可能为 `None`），也可以读取[适配器](ModelAdapter.md)流末尾的 `UniResponse`。最终文本已经包含前面流式显示的增量，不要再追加一次。

## 按顺序显示图文

只需要图片时，直接读取 `response.images`。如果文字和图片交错出现，按 `output_items` 的顺序渲染。这些块属于**同一条回答**，不是多个候选答案。

```python
from amrita_core.types.response import ImageOutput, TextOutput, UniResponse

response = UniResponse(
    output_items=[
        TextOutput(text="Before"),
        ImageOutput(mime_type="image/png", file_id="file_42"),
        TextOutput(text="After"),
    ]
)
assert response.images[0].file_id == "file_42"

for item in response.output_items or []:
    if isinstance(item, TextOutput):
        print(item.text)
    elif isinstance(item, ImageOutput):
        print(item.mime_type, item.file_id)
```

- `ImageOutput` 可以携带 Base64 `data`、`url` 或供应商的 `file_id`。即使 `content` 为空，也可能有有效的纯图片回答。能表示图片输出不等于文本模型具备生图能力。
- 用 `response.audios` 和 `response.files` 提取音频和文件。不要默认信任返回的文件、链接和内联数据，也不要直接把整个块写入日志或将媒体附加到历史消息。
- `model_dump()` 排除媒体块和 `UnknownOutput` 的 `data`，并不等于媒体备份。如需保留纯内联图片，应单独保存图片并记录可长期使用的引用。
- `tool_calls` 只包含需要应用执行的调用。`output_items` 中的服务端工具调用和结果**不需要再次执行**。
- `reasoning_content` 便于读取文本。需要独立签名和不透明数据时应保留各推理块，不要展示加密载荷。
- `refusal` 表示模型拒答，与供应商过滤不同。请结合 `safety` 和[响应元数据](RequestMetadata.md)判断是否被拦截或未完成。`citations`、`annotations` 和 `logprobs` 取决于供应商及请求参数。

## 直接读取生成速度

```python
metrics = response.metrics
if metrics.tokens_per_second is not None:
    print(f"{metrics.tokens_per_second:.1f} tokens/s", metrics.tokens_per_second_source)
if metrics.ttft_ms is not None:
    print(f"TTFT: {metrics.ttft_ms:.0f} ms")
```

`ResponseMetrics` 的时间单位是毫秒，速率单位是 tokens/s。无法测得的值为 `None`，而不是零。

| 字段 | 含义 |
| --- | --- |
| `tokens_per_second` | 优先采用供应商直接上报的速度，其次按供应商的生成 token 数和生成耗时计算，最后在条件允许时根据流式输出估算。比较不同请求前先查看 `tokens_per_second_source`。 |
| `prompt_tokens_per_second` | 输入处理速度，不是输出生成速度。 |
| `client_tokens_per_second` | 流式估算值，使用首末有效输出之间的时间。每块可能含多个 token，速率不是精确测量值。 |
| `effective_tokens_per_second` | 输出 token 数除以客户端耗时（秒）。包含输入处理和网络延迟，不能当作解码速度。 |
| `latency_ms` | 客户端经过的时间，不仅包含生成过程。用输出 token 数除以它不能得到模型解码速度。 |
| `ttft_ms`、`ttft_source` | 首次有效输出延迟及来源。空事件、角色声明、仅含用量的块不计入。非流式请求若没有供应商上报的 TTFT，就无法得到该指标。 |
| `queue_time_ms`、`prompt_time_ms`、`completion_time_ms`、`total_time_ms` | 供应商上报的各阶段及总耗时，不应再加上客户端耗时。 |
| `is_stream`、`retry_count`、`fallback_count` | 调用模式及 Core 可见的重试和降级次数，不包含 SDK 内部不可见的重试。 |

`provider` 表示直接上报（如 llama.cpp 的 `timings.predicted_per_second`），`provider_derived` 表示根据供应商统计换算（如 Ollama 的 `eval_count` 和纳秒单位的 `eval_duration`），`estimated` 表示估算，`client` 表示客户端测量。`client_latency_ms` 和 `client_ttft_ms` 保留本地观测值。

## 用量与计费

`response.usage` 可能为 `None`。`UniResponseUsage` 记录 `prompt_tokens`、`completion_tokens` 和 `total_tokens`。推理、音频、图片、预测和缓存 token 可能已经包含在总量里，**不要把明细再加一次**。`cache_hit` 表示缓存读取，`cache_miss` 表示未命中，`cache_creation_5m` 和 `cache_creation_1h` 是 `cache_creation` 的分项。`server_tool_usage` 记录服务调用次数而非 token 数。单次请求的计费记录见 [BillingRecord](BillingRecord.md)。

## 配置与适配器兼容性

- `config.response.collect_metrics` 默认为 `True`，设为 `False` 可关闭框架侧测量。
- `config.response.include_raw_response` 默认为 `False`。开启后，`raw_response` 可能是 SDK 响应对象或最后的流式块，不是完整的流回放。`model_dump()` 会排除它。读取特定扩展信息时优先使用 `metadata.provider_metadata`、`usage.details` 和 `metrics.details`。
- 旧适配器仍可只提供 `content` 和 `tool_calls`，没有 `output_items` 时回退到这些字段。从内容块构造响应时可省略 `content`、`reasoning_content`、`refusal` 和 `tool_calls`，由模型自动提取。显式提供的非 `None` 值优先。
