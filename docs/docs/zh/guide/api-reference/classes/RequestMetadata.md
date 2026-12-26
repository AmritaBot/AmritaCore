# RequestMetadata

从 [UniResponse](UniResponse.md) 的 `metadata` 读取请求身份、供应商信息和停止状态。缺失的可选字段为 `None`。

## 三种 ID

| 字段 | 使用场景 |
| --- | --- |
| `request_id` | Core 内部请求 ID，默认生成 UUID。 |
| `original_request_id` | 供应商 HTTP 请求追踪 ID，排查 API 问题时使用。 |
| `response_id` | 供应商响应对象 ID，如 `resp_…`、`chatcmpl_…` 或 `msg_…`。`previous_response_id` 可关联前一个响应。 |

## 来源与时间

- `provider` 是供应商，`adapter` 是协议适配器。多个供应商可以共用同一适配器。`preset_name` 标识使用的预设。
- `requested_model` 是请求指定的模型，`model` 是返回的模型（缺省为 `"__NOT_GIVEN__"`）。其他可选信息包括 `model_version`、`system_fingerprint` 和 `service_tier`。
- `created_at`、`completed_at` 是时间戳。客户端耗时请读取 `response.metrics`。其他供应商特有字段见 `provider_metadata`。

## 状态与停止原因

`status` 说明请求状态，`stop_reason` 说明停止生成的原因。例如，已完成的请求可以返回 `tool_use`，此时 Agent 仍需继续执行。诊断时查看 `raw_stop_reason` 和 `incomplete_details`，不要把所有 `incomplete` 都当作超出 token 上限。

| `stop_reason` | 含义 |
| --- | --- |
| `end_turn`、`stop_sequence` | 自然结束或命中停止序列。实际序列可见 `stop_sequence`。 |
| `max_tokens`、`context_length` | 达到生成上限或超出上下文窗口。 |
| `tool_use`、`pause_turn` | 工具调用或暂停回合。 |
| `refusal`、`content_filter` | 模型拒答或供应商过滤。 |
| `malformed_tool_call`、`resource_exhausted` | 工具调用格式错误或资源不足。 |
| `other` | 未识别的停止原因。 |
