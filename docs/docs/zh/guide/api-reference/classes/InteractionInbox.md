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

### `await offer(content, *, source="user", metadata=None) -> OfferResult`

投递一条消息供下一次排空。

- `begin()` 之前：首个 Step 边界送达。
- ReAct 轮次运行期间：两次工具轮次之间送达（step 工作流），或下一轮之前送达
  （legacy ReAct）。
- 运行结束后：`accepted=False`，`reason="no_active_run"`。

`content` 为 `str` 时原样插入；其他值转成字符串。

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
