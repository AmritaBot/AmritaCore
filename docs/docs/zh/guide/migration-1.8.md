# 迁移指南：1.7 -> 1.8

AmritaCore 1.8 用会话级交互收件箱取代基于流的 peer input。旧的反向流接口在内置
ReAct 策略下仍可用至 2.0，但新代码应使用 `chat.interaction`。

## 一览

| 变化                                    | 需要做什么                                                                                                                              |
| --------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `chat.io_stream.send_to_producer(text)` | 优先改用 `await chat.interaction.offer(text)`。旧调用在 ReAct 轮次中仍能到达上下文（转入收件箱 backlog），但已弃用。                    |
| 插入的消息                              | 不再有 `[peer message]` 前缀。消息是普通 `user` 消息；来源信息在 `Message.interaction_metadata` 中（不序列化，也不会发给 provider）。   |
| 可见时机                                | step 工作流：Step 边界以及**两次工具轮次之间**；legacy ReAct：每轮之前。**运行结束后** offer 会被拒绝，而不是静默丢弃。                 |
| 停止本轮                                | `await chat.interaction.request_stop("graceful")` 停在声明的挂起点，然后收尾并提交。`"immediate"` 取消本轮且不提交。                    |
| 自定义工作流/策略                       | Core 不再替它们占用反向通道。若策略自行读取 `get_producer_input_generator()`，行为不变；若想改用收件箱，调用 `strategy.drain_inbox()`。 |

## 1. 用 offer 取代 push

```python
# 之前
await chat.io_stream.send_to_producer("also check the second page")

# 之后
result = await chat.interaction.offer(
    "also check the second page", metadata={"channel": "ui"}
)
# 仍 pending 时可撤回。
await chat.interaction.revoke(result.handle.id)
```

同一时刻只有一条待投递消息。占用时再次 offer 会替换，并返回 `replaced`，UI
可据此恢复被替换的文本。

## 2. 上下文中不再有标记

`[peer message]` 已移除。模型会把文本当作普通用户追问读取。若你原先依赖该标记
在 system prompt 中过滤不可信输入，请改为在 offer **之前**校验来源——metadata
对模型不可见。

## 3. 停止

```python
await chat.interaction.request_stop("graceful")  # 仅 step 工作流
await chat.interaction.request_stop("immediate")  # 任意工作流
```

`graceful` 要求工作流声明挂起点；内置 step 工作流声明了
`SuspendEnum.STEP_BOUNDARY`。没有声明的工作流会升级为 `immediate`。若流上已有
其他等待者（你自己的 suspend/resume），调用会返回 `reason="already_suspending"`
且不会取消本轮。

## 4. 兼容窗口

- `send_to_producer()` 在 1.8 中仍可用于内置 ReAct 策略，2.0 移除。
- `BaseReActAgentStrategy.drain_peer_input()` 保留为 `drain_inbox()` 的弃用别名。
- 自行消费反向流的工作流不受影响；Core 只在内置 ReAct 调用点读取它。

## 5. 读取模型响应

- 旧适配器可继续提供 `content` 和 `tool_calls`。图片可能没有附带文字，不要仅凭空文本丢弃回答。按顺序展示图文时使用 [UniResponse.output_items](api-reference/classes/UniResponse.md)。
- OpenAI Responses 的响应对象 ID 改读 `metadata.response_id`。`metadata.original_request_id` 用于 HTTP 追踪，可能为 `None`。
- 不要把自然结束当作命中停止序列，也不要把 `content_filter` 当作 `refusal`。诊断时用 `metadata.raw_stop_reason` 查看原始值。
- 显示生成速度时读取 `response.metrics.tokens_per_second`，缺失时不要显示为零。原始响应默认不保留。

## 检查清单

- 生产端把 `send_to_producer` 替换为 `chat.interaction.offer`。
- 移除对 `[peer message]` 前缀的假设。
- 自定义工作流/策略：决定是排空收件箱还是继续消费反向流。
- 重新检查“停止”体验：graceful 仍可能执行一次收尾补全轮次。
