# InteractionInbox

每个 [ChatObject](ChatObject.md) 通过 `chat.interaction` 暴露的本轮交互状态。

## 说明

收件箱用显式的会话语义取代反向流 “peer input” 路径。它只属于一轮，因此停止信号
只会作用于被 arm 的那一轮。

消息以**普通 `user` 消息**插入上下文——没有前缀或标记。来源信息放在
`Message.interaction_metadata` 中，该字段不参与序列化，因此 provider payload 与持久化记忆
都不会看到它。

同一时刻只有一条待投递消息：占用时再次 offer 会替换，并返回被替换的 handle
（拒绝队列的原因：多条待投递时，“这是哪条气泡？”和“revoke 撤掉的是哪条？”
都不再有唯一答案）。

## 方法

### `await offer(content, *, source="user", metadata=None, send_notice=False) -> OfferResult`

投递一条消息供下一次排空。

- `begin()` 之前：首个 Step 边界送达。
- ReAct 轮次运行期间：两次工具轮次之间送达（step 工作流），或下一轮之前送达
  （legacy ReAct）。
- 运行结束后：`accepted=False`，`reason="no_active_run"`。

字符串和多模态列表会直接传给消息构造器，其他值转成字符串。

自 1.9.0 起，可用 `await chat.interaction.offer("继续检查", send_notice=True)`
为**这一条消息**开启通知。默认关闭，没有全局配置。开启后，输出流消费者会收到
完整内容和调用方提供的元数据，请注意敏感信息。

通知是 `content=""` 的 `MessageWithMetadata`。读取 `chunk.metadata`，
筛选 `type == "interaction"`，按 `id` 关联事件。针对静态类型检查器，可显式
缩窄通用的元数据类型：

```python
from typing import cast
from amrita_core import InteractionMetadata
from amrita_core.contents import MessageWithMetadata

if isinstance(chunk, MessageWithMetadata) and chunk.metadata["type"] == "interaction":
    notice = cast(InteractionMetadata, chunk.get_metadata())
    print(notice["id"], notice["content"])
```

`extra_type` 的取值为：

- `offered`：投递成功。被拒绝的消息不通知。
- `replaced`：旧消息被替换。新消息独立决定是否发送 `offered`。
- `revoked`：成功撤销。
- `consumed`：内置 Agent 已将消息追加到上下文，不代表模型已收到。

`InteractionMetadata` 包含 `source`、`content`、`metadata`、`created_at` 和
`consumed_at`（仅消费时有值）。`consumed` 携带实际插入的内容。自定义策略在
追加成功后调用 `inbox.notify_consumed(item, message.content)`；仅 `take_all()`
不会触发通知。通知按序异步发送，队列满或发送失败时可能丢失，不影响投递。

### `await revoke(handle_id) -> RevokeStatus`

- `REVOKED` —— 仍 pending，已移除。
- `TOO_LATE` —— 本轮已经取走它。
- `NOT_FOUND` —— 从未入队或已撤销。

### `await peek() -> PendingInput | None`

读取 pending 消息但不取走。

### `take_all() -> list[PendingInput]`

原子地取出 pending（先）与 legacy backlog（按序）。由策略排空时调用，用户代码
通常不需要直接调用。

### `push_backlog(content, *, source="peer")`

把旧接口 `send_to_producer` 的消息排入 backlog 等待下次排空。有界
（`MAX_BACKLOG`），并与单条 pending 槽分开，避免多条旧消息被折叠成一条。

### `await request_stop(mode="graceful" | "immediate") -> StopResult`

- `graceful`：在工作流声明的挂起点 arm `wait_to_suspend`，等到解释器真正停住后
  设置停止标志并 resume。本轮在收尾后结束，且上下文仍会提交。未声明挂起点时
  升级为 `immediate`。
- `immediate`：取消本轮任务；上下文**不会**提交。
- 若流上已有其他等待者：`accepted=False`，`reason="already_suspending"`。
- 超时路径：取消本轮 in-flight 工具调用一次，重新 arm 一次，然后升级为
  `immediate`。无论如何都会 resume 流。

### `await wait_stopped(timeout=None) -> bool`

等待本轮结束。

### `finish()`

由 `ChatObject` 在本轮结束时调用：拒绝后续 offer、释放挂起的等待者并设置
stopped 事件。

## 数据结构

- `PendingInput` —— `id`、`content`、`source`、`metadata`、`created_at`
- `OfferResult` —— `handle`、`replaced`、`accepted`、`reason`
- `StopResult` —— `accepted`、`mode`、`parked`、`reason`、`latency`
- `InteractionSpec` —— `points`、`boundary`；`graceful` 为 `bool(points)`
- `StopMode`、`RevokeStatus` —— 字符串枚举

## 示例

```python
async with chat.begin():
    result = await chat.interaction.offer(
        "also check the second page", metadata={"channel": "ui"}
    )
    # 仍 pending 时可撤回。
    await chat.interaction.revoke(result.handle.id)

    stop = await chat.interaction.request_stop("graceful")
    print(stop.to_public())
```

## 相关文档

- [挂起与恢复](../../advanced/suspend.md)
- [流式](../../tutorials/streaming.md)
- [ChatObject](ChatObject.md)
