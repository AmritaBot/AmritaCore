# Suspend & Resume

## The Mechanism

Every `ChatObject` owns a `SuspendObjectStream` (in AmritaSense terms, the
workflow is the producer; your code is the consumer). The stream supports
**suspension**: the producer blocks at marked points until an external
`resume()`.

- `wait_to_suspend(tags)` — request the producer to block at tagged break points
- `resume()` — release it
- `@Node(SuspendEnum.X)` tags double as break points (e.g. `STEP_INTRO`,
  `MEMORY`, `COMPLE`)

```python
import asyncio


async def interactive(chat):
    stream = chat.io_stream
    suspend_task = asyncio.create_task(stream.wait_to_suspend("ChatObject::step_intro"))
    run_task = asyncio.create_task(chat.begin())
    await suspend_task  # producer is now paused at a Step boundary
    # ... inspect or inject ...
    stream.resume()  # let the agent continue
    await run_task
```

> Core recaps the Sense mechanics here; the full API is at
> [sense.amritabot.com — SuspendObjectStream](https://sense.amritabot.com/reference/api/suspend-object-stream).

## The Bidirectional Stream

The stream has **two independent channels**:

| Direction    | Producer API                        | Consumer API                            |
| ------------ | ----------------------------------- | --------------------------------------- |
| Agent -> You | `yield_response()`, `push_object()` | `get_response_generator()`              |
| You -> Agent | `chat.interaction`                  | `offer()`, `revoke()`, `request_stop()` |

The legacy reverse channel (`get_producer_input_generator()` /
`send_to_producer()`) is still readable by the built-in ReAct strategy, but the
interaction inbox is the supported path.

### Interaction Inbox

Each running `ChatObject` owns one inbox. Offered messages are inserted into
the conversation context as **plain `user` messages** — no prefix or marker —
with provenance in `Message.interaction_metadata` (excluded from provider payloads and
persisted memory):

```python
result = await chat.interaction.offer("look at the second page too")
await chat.interaction.revoke(result.handle.id)   # only while pending
```

- offered **before `begin()`** -> visible at the first Step boundary
- offered **while the agent works** -> visible between tool rounds (step
  workflow) or before the next round (legacy ReAct)
- offered **after the run** -> rejected (`accepted=False`,
  `reason="no_active_run"`)

### Stopping a Turn

```python
await chat.interaction.request_stop("graceful")
await chat.interaction.request_stop("immediate")
```

`graceful` arms `wait_to_suspend` on the workflow's declared point (the step
loop uses `SuspendEnum.STEP_BOUNDARY`, the iteration condition). The
interpreter parks **before** the condition is evaluated; on resume the stop
flag makes it return `False`, so the run ends after wind-down and still commits
its context. `immediate` cancels the turn task and does not commit.

Graceful is unavailable when the workflow declares no point; it then escalates
to `immediate`. If another waiter already owns the stream (your own
suspend/resume), the request returns `reason="already_suspending"` instead of
cancelling the turn.

This enables human-in-the-loop feedback, external context injection, and
streaming inputs. See [Streaming](../tutorials/streaming.md) for the practical
usage.

## Rules

- One consumer per direction: generator _or_ callback (not both)
- After `set_queue_done()`, `yield_response` raises
  `StreamStateError("Queue is closed.")` — but only when no callback is
  configured; with a callback the chunk is delivered through it instead
- After `send_done_to_producer()`, `send_to_producer` raises
  `StreamStateError("Reverse queue is closed.")` immediately (it does not wait
  on the queue)

## Next

[The Step Loop](step-loop.md) — the built-in step-driven ReAct loop (opt-in:
pass `workflow=_step_workflow_rendered`).
