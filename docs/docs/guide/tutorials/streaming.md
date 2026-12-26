# 3. Streaming and Callbacks

## Goal of This Chapter

See your agent's output as it is produced — and read the structured events
hiding inside the stream. By the end you will be able to:

- Consume the stream with an async generator (pull) or a callback (push)
- Tell plain text chunks from `MessageWithMetadata` events
- Push messages _back_ to the agent through the reverse channel

## Concepts at a Glance (introduced only when needed)

- **`SuspendObjectStream`**: the bidirectional channel every `ChatObject` owns.
  The workflow writes into it; your code reads from it.
- **`MessageWithMetadata`**: a structured event (step boundary, tool call,
  reasoning chunk) that travels alongside plain text.

## 1. Stream the Response

Every `ChatObject` exposes `chat.io_stream` — a `SuspendObjectStream`. In
AmritaSense terms, the workflow is the _producer_ and your code is the
_consumer_; you read the response with an async generator:

```python
async with chat.begin():
    async for msg in chat.io_stream.get_response_generator():
        print(msg, end="", flush=True)
```

## 2. Two Kinds of Items

The stream carries **two** item types:

| Item                  | Meaning                                                          |
| --------------------- | ---------------------------------------------------------------- |
| `str`                 | A plain text chunk (token-by-token)                              |
| `MessageWithMetadata` | Structured events: step boundaries, tool calls, reasoning chunks |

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

> **Do not concatenate every item.** A `str` chunk and a reasoning chunk are
> different things: calling `msg.get_content()` on both and joining the results
> folds the model's thinking into the answer. Branch on the type (or on
> `metadata["type"]`) as above. `chat.full_response()` already does this for
> you and returns the answer alone.

### Common metadata types

| `type`            | `extra_type`         | Emitted when                                                 |
| ----------------- | -------------------- | ------------------------------------------------------------ |
| `step`            | `decompose`          | The strategy decides simple vs DAG plan                      |
| `step`            | `intro` / `leave`    | A Step starts / ends (with summary)                          |
| `step`            | `stall` / `compress` | Stall detected / history compressed                          |
| `function_call`   | —                    | A tool starts (`is_done=False`) or finishes (`is_done=True`) |
| `reasoning_chunk` | `cot_chunk`          | Thinking-mode reasoning streamed                             |

> `step` metadata only exists while the **step-loop workflow** is active
> (`get_chatobject(..., workflow=step_workflow_rendered)`); the default
> simple-chat workflow never emits it.

## 3. Callback-Based Consumption

Prefer push over pull? Register a callback instead of reading the generator:

```python
from amrita_core import SuspendObjectStream

stream = SuspendObjectStream(callback=on_chunk)
```

> Only one consumption mode is allowed per stream — generator _or_ callback.

## 4. Session Interaction (Offer -> Agent)

Mid-turn input is a first-class session operation, not a side band of the
output stream. Every running `ChatObject` exposes an interaction inbox:

```python
handle = (
    await chat.interaction.offer(
        "IMPORTANT: end your final answer with the exact line: [inbox-acked]",
        metadata={"channel": "ui"},
    )
).handle

# Withdraw it while it is still pending.
await chat.interaction.revoke(handle.id)
```

- The message is inserted as a **plain `user` message** — no prefix or marker.
  Provenance travels in `Message.interaction_metadata`, which is excluded from provider
  payloads and persisted memory.
- One message is pending at a time. Offering while occupied replaces it and
  returns the displaced handle, so the caller can restore the text box.
- Messages offered **before `begin()`** are visible at the first Step boundary.
- With the step workflow, messages offered **while the agent works** become
  visible **between tool rounds**; the legacy ReAct loop drains before each
  round.
- Messages offered **after the run finishes** are rejected
  (`OfferResult.accepted is False`, `reason="no_active_run"`).

Use `request_stop()` to end the turn:

```python
await chat.interaction.request_stop(
    "graceful"
)  # park at a Step boundary, then wind down
await chat.interaction.request_stop("immediate")  # cancel the turn task
```

`graceful` requires the workflow to declare a suspend point (the built-in step
workflow does); otherwise it escalates to `immediate`. `immediate` does **not**
commit the turn to memory.

> **Legacy API.** `send_to_producer()` still works with the built-in ReAct
> strategy: items are forwarded into the inbox backlog in order. It is
> deprecated in favour of `chat.interaction.offer()` and will be removed in
> 2.0. Workflows that read the reverse channel themselves are not affected.

See [Suspend/Resume](../advanced/suspend.md) for the full picture.

## What Just Happened

- The stream is pull-based (`get_response_generator`) or push-based (callback)
- Structured metadata travels alongside plain text
- The reverse channel lets you inject context at Step boundaries

## Next

[4. Events and Hooks](event-hooks.md) — intercept the pipeline programmatically.
