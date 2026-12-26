# 3. 流式与回调

## 本章目标

看到 agent 输出实时产生——并读懂藏在流里的结构化事件。学完你能：

- 用异步生成器（拉）或回调（推）消费流
- 区分纯文本 chunk 与 `MessageWithMetadata` 事件
- 通过反向通道把消息*推回*给 agent

## 概念速览（用到才讲）

- **`SuspendObjectStream`**：每个 `ChatObject` 拥有的双向通道。工作流写入它；
  你的代码从它读取。
- **`MessageWithMetadata`**：与纯文本同行的结构化事件（Step 边界、工具调用、
  推理 chunk）。

## 1. 流式读取响应

每个 `ChatObject` 暴露 `chat.io_stream`——一个 `SuspendObjectStream`。
用 AmritaSense 的术语：工作流是 _producer_，你的代码是 _consumer_；
用异步生成器读取响应：

```python
async with chat.begin():
    async for msg in chat.io_stream.get_response_generator():
        print(msg, end="", flush=True)
```

## 2. 两种条目

流携带**两种**条目：

| 条目                  | 含义                                        |
| --------------------- | ------------------------------------------- |
| `str`                 | 纯文本 chunk（逐 token）                    |
| `MessageWithMetadata` | 结构化事件：Step 边界、工具调用、推理 chunk |

```python
async with chat.begin():
    async for msg in chat.io_stream.get_response_generator():
        if isinstance(msg, str):
            print(msg, end="", flush=True)
        else:
            content = getattr(msg, "content", None)
            meta = getattr(msg, "metadata", None)
            if content:
                print(f"\n[{meta}] {content}", flush=True)
```

> **不要把每个条目都拼起来。** `str` chunk 与推理 chunk 是两种东西：对两者都调
> `msg.get_content()` 再把结果拼接，会把模型的思考混进答案。请像上面那样按类型
> （或按 `metadata["type"]`）分支。`chat.full_response()` 已经替你做了这件事，
> 只返回答案。

### 常见元数据类型

| `type`            | `extra_type`         | 触发时机                                            |
| ----------------- | -------------------- | --------------------------------------------------- |
| `step`            | `decompose`          | 策略决定 simple 还是 DAG 规划                       |
| `step`            | `intro` / `leave`    | Step 开始 / 结束（带摘要）                          |
| `step`            | `stall` / `compress` | 检测到停滞 / 历史压缩                               |
| `function_call`   | —                    | 工具开始（`is_done=False`）或结束（`is_done=True`） |
| `reasoning_chunk` | `cot_chunk`          | thinking 模式推理流式输出                           |

> `step` 元数据只在 **step 循环工作流** 激活时存在
> （`get_chatobject(..., workflow=step_workflow_rendered)`）；默认的
> 简单对话工作流从不发出它。

## 3. 基于回调的消费

喜欢推而不是拉？注册回调代替读取生成器：

```python
from amrita_core import SuspendObjectStream

stream = SuspendObjectStream(callback=on_chunk)
```

> 每个流只允许一种消费方式——生成器 _或_ 回调。

## 4. 会话交互（Offer -> Agent）

轮内输入是会话级的一等操作，而不是输出流的旁路通道。每个运行中的 `ChatObject`
都暴露一个交互收件箱：

```python
handle = (
    await chat.interaction.offer(
        "IMPORTANT: end your final answer with the exact line: [inbox-acked]",
        metadata={"channel": "ui"},
    )
).handle

# 仍处于 pending 时可以撤回。
await chat.interaction.revoke(handle.id)
```

- 消息以**普通 `user` 消息**插入——没有前缀或标记。来源信息放在
  `Message.interaction_metadata` 中，该字段不会进入 provider payload，也不会被持久化。
- 同一时刻只有一条待投递消息。占用时再次 offer 会替换它，并返回被替换的
  handle，调用方可据此恢复输入框内容。
- **`begin()` 之前** offer 的消息在首个 Step 边界可见。
- 使用 step 工作流时，**agent 工作期间** offer 的消息在**两次工具轮次之间**可见；
  legacy ReAct 循环则在每轮开始前排空。
- **运行结束后** offer 会被拒绝（`OfferResult.accepted is False`，
  `reason="no_active_run"`）。

结束本轮使用 `request_stop()`：

```python
await chat.interaction.request_stop("graceful")  # 停在 Step 边界后收尾
await chat.interaction.request_stop("immediate")  # 直接取消任务
```

`graceful` 要求工作流声明了挂起点（内置 step 工作流已声明）；否则会升级为
`immediate`。`immediate` **不会**把本轮提交到记忆。

> **旧接口。** 内置 ReAct 策略仍然支持 `send_to_producer()`：消息会按序转入
> 收件箱 backlog。该接口已弃用，推荐使用 `chat.interaction.offer()`，并将在 2.0
> 移除。自行读取反向通道的工作流不受影响。

完整机制见[挂起/恢复](../advanced/suspend.md)。

## 刚才发生了什么

- 流既可拉取（`get_response_generator`）也可推送（回调）
- 结构化元数据与纯文本同行
- 反向通道让你在 Step 边界注入上下文

## 下一步

[4. 事件与钩子](event-hooks.md)——以编程方式拦截管线。
