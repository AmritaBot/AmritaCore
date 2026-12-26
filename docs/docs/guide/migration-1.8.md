# Migration Guide: 1.7 -> 1.8

AmritaCore 1.8 replaces the stream-based peer input with a session-level
interaction inbox. The old reverse-stream API keeps working with the built-in
ReAct strategy until 2.0, but new code should use `chat.interaction`.

## At a Glance

| Changed                                 | What to do                                                                                                                                                                                        |
| --------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `chat.io_stream.send_to_producer(text)` | Prefer `await chat.interaction.offer(text)`. The old call still reaches the context in a ReAct turn (forwarded into the inbox backlog) and is deprecated.                                         |
| Inserted messages                       | No `[peer message]` prefix any more. Messages are plain `user` messages; source data is in `Message.interaction_metadata` (not serialized, never sent to the provider).                           |
| Delivery points                         | Step workflow: at a Step boundary and **between tool rounds**. Legacy ReAct: before each round. Offered **after** the run is rejected instead of silently dropped.                                |
| Stopping a turn                         | `await chat.interaction.request_stop("graceful")` parks at a declared suspend point, then winds down and commits. `"immediate"` cancels the turn and does not commit.                             |
| Custom workflows/strategies             | Core no longer claims the reverse channel for them. If your strategy reads `get_producer_input_generator()` itself, nothing changes; call `strategy.drain_inbox()` if you want the inbox instead. |

## 1. Offering Instead of Pushing

```python
# before
await chat.io_stream.send_to_producer("also check the second page")

# after
result = await chat.interaction.offer(
    "also check the second page", metadata={"channel": "ui"}
)
# Withdraw while it is still pending.
await chat.interaction.revoke(result.handle.id)
```

Only one message is pending at a time. Offering while occupied replaces the
entry and returns `replaced`, so the UI can restore the displaced text.

## 2. No Marker in the Context

`[peer message]` has been removed. The model reads the text as an ordinary
user follow-up. If you relied on the marker to filter untrusted input in a
system prompt, validate the source **before** offering instead — the metadata
is not visible to the model.

## 3. Stopping

```python
await chat.interaction.request_stop("graceful")  # step workflow only
await chat.interaction.request_stop("immediate")  # any workflow
```

`graceful` requires the workflow to declare a suspend point; the built-in step
workflow declares `SuspendEnum.STEP_BOUNDARY`. A workflow without one escalates
to `immediate`. If another waiter already owns the stream (your own
suspend/resume), the call returns `reason="already_suspending"` and does not
cancel the turn.

## 4. Compatibility Window

- `send_to_producer()` keeps working for the built-in ReAct strategies in 1.8
  and is removed in 2.0.
- `BaseReActAgentStrategy.drain_peer_input()` remains as a deprecated alias for
  `drain_inbox()`.
- Workflows that consume the reverse stream themselves are unaffected; Core
  only reads it from the built-in ReAct call sites.

## 5. Reading model responses

- Existing adapters can keep providing `content` and `tool_calls`. Do not discard empty text before checking for images. Render [UniResponse.output_items](api-reference/classes/UniResponse.md) to preserve mixed output order.
- For OpenAI Responses, read the response object ID from `metadata.response_id`. Reserve `metadata.original_request_id` for HTTP tracing; it can be `None`.
- Distinguish natural completion from a matched stop sequence, and `content_filter` from `refusal`. Inspect `metadata.raw_stop_reason` for the provider value.
- Read `response.metrics.tokens_per_second` for generation speed. Treat `None` as unavailable, not zero. Raw response retention is off by default.

## Checklist

- Replace `send_to_producer` with `chat.interaction.offer` in producers.
- Remove assumptions about the `[peer message]` prefix.
- If you built a custom workflow/strategy, decide whether it drains the inbox
  or keeps consuming the reverse stream.
- Re-check "stop" UX: graceful may still run a wind-down completion round.
