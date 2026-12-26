# 挂起与恢复

## 机制

每个 `ChatObject` 拥有一个 `SuspendObjectStream`（用 AmritaSense 的术语：
工作流是 producer，你的代码是 consumer）。流支持**挂起**：producer 在标记点
阻塞，直到外部 `resume()`。

- `wait_to_suspend(tags)` —— 请求 producer 在带标签的断点阻塞
- `resume()` —— 释放它
- `@Node(SuspendEnum.X)` 标签兼作断点（如 `STEP_INTRO`、`MEMORY`、`COMPLE`）

```python
import asyncio


async def interactive(chat):
    stream = chat.io_stream
    suspend_task = asyncio.create_task(stream.wait_to_suspend("ChatObject::step_intro"))
    run_task = asyncio.create_task(chat.begin())
    await suspend_task  # producer 现在停在 Step 边界
    # ... 检查或注入 ...
    stream.resume()  # 让 agent 继续
    await run_task
```

> Core 在此回顾 Sense 机制；完整 API 见
> [sense.amritabot.com — SuspendObjectStream](https://sense.amritabot.com/reference/api/suspend-object-stream)。

## 双向流

流有**两条独立通道**：

| 方向        | Producer API                        | Consumer API                            |
| ----------- | ----------------------------------- | --------------------------------------- |
| Agent -> 你 | `yield_response()`、`push_object()` | `get_response_generator()`              |
| 你 -> Agent | `chat.interaction`                  | `offer()`、`revoke()`、`request_stop()` |

旧的反向通道（`get_producer_input_generator()` / `send_to_producer()`）仍可被
内置 ReAct 策略读取，但受支持的路径是交互收件箱。

### 交互收件箱

每个运行中的 `ChatObject` 拥有一个收件箱。offer 的消息以**普通 `user` 消息**
插入对话上下文——没有前缀或标记——来源信息放在 `Message.interaction_metadata` 中（不会进入
provider payload，也不会被持久化）：

```python
result = await chat.interaction.offer("look at the second page too")
await chat.interaction.revoke(result.handle.id)   # 仅 pending 时有效
```

- **`begin()` 之前** offer -> 首个 Step 边界可见
- **agent 工作期间** offer -> 两次工具轮次之间可见（step 工作流），或下一轮之前可见（legacy ReAct）
- **运行结束后** offer -> 被拒绝（`accepted=False`，`reason="no_active_run"`）

### 停止本轮

```python
await chat.interaction.request_stop("graceful")
await chat.interaction.request_stop("immediate")
```

`graceful` 会在工作流声明的挂起点上 arm `wait_to_suspend`（step 循环使用
`SuspendEnum.STEP_BOUNDARY`，即迭代条件节点）。解释器在条件求值**之前**停住；
resume 后停止标志使条件返回 `False`，因此本轮在收尾后结束，且上下文仍会提交。
`immediate` 直接取消任务且不提交。

若工作流没有声明挂起点，graceful 会升级为 `immediate`。若流上已有其他等待者
（你自己的 suspend/resume），请求会返回 `reason="already_suspending"`，而不会
取消本轮。

这实现了人机协同反馈、外部上下文注入与流式输入。实践用法见
[流式](../tutorials/streaming.md)。

## 规则

- 每方向单一 consumer：生成器 _或_ 回调（不能同时）
- `set_queue_done()` 后，`yield_response` 抛
  `StreamStateError("Queue is closed.")`——但仅在未配置回调时；配置了回调时
  该块改由回调投递
- `send_done_to_producer()` 后，`send_to_producer` 立即抛
  `StreamStateError("Reverse queue is closed.")`（不会等待队列）

## 下一步

[Step 循环](step-loop.md)——内置 Step 驱动 ReAct 循环（显式启用：传 `workflow=_step_workflow_rendered`）。
