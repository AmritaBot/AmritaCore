# InteractionInbox

Per-turn interaction state exposed as `chat.interaction` on every
[ChatObject](ChatObject.md).

## Description

The inbox replaces the reverse-stream "peer input" path with explicit session
semantics. It is bound to one turn, so a stop signal can only reach the turn it
was armed on.

Messages are inserted into the context as **plain `user` messages** — there is
no prefix or marker. Provenance travels in `Message.interaction_metadata`, a field excluded
from serialization, so provider payloads and persisted memory never see it.

One message is pending at a time: offering while occupied replaces the entry
and returns the displaced handle (a queue was rejected because "which bubble is
this?" and "which one did revoke remove?" would stop having a single answer).

## Methods

### `await offer(content, *, source="user", metadata=None, send_notice=False) -> OfferResult`

Park one message for the next drain.

- Before `begin()`: delivered at the first Step boundary.
- While a ReAct turn runs: delivered between tool rounds (step workflow) or
  before the next round (legacy ReAct).
- After the turn finished: `accepted=False`, `reason="no_active_run"`.

Strings and multimodal lists go directly to the message constructor. Other values are stringified.

Since 1.9.0, `await chat.interaction.offer("Continue", send_notice=True)` opts
**this input only** into notices. There is no global setting. This exposes the
full input and caller metadata to output stream consumers.

Notices are `MessageWithMetadata` chunks with empty outer `content`. Filter
`chunk.metadata` by `type == "interaction"` and correlate by `id`. For typed
Python consumers, narrow the generic metadata type explicitly:

```python
from typing import cast
from amrita_core import InteractionMetadata
from amrita_core.contents import MessageWithMetadata

if isinstance(chunk, MessageWithMetadata) and chunk.metadata["type"] == "interaction":
    notice = cast(InteractionMetadata, chunk.get_metadata())
    print(notice["id"], notice["content"])
```

The
`extra_type` identifies the event:

- `offered`: accepted into the inbox. Rejected offers emit nothing.
- `replaced`: the old input was displaced. The new input independently opts into `offered`.
- `revoked`: successfully withdrawn.
- `consumed`: appended to context by the built-in agent, not necessarily seen by the model.

`InteractionMetadata` includes `source`, `content`, `metadata`, `created_at` and
`consumed_at` (set only on consumption). `consumed` carries the actual inserted
content. Custom strategies should call `inbox.notify_consumed(item, message.content)`
after appending; `take_all()` alone does not emit it. Notices are asynchronous,
ordered and best effort. Overflow or delivery failure does not undo the offer.

### `await revoke(handle_id) -> RevokeStatus`

- `REVOKED` — pending and removed.
- `TOO_LATE` — the run already took it.
- `NOT_FOUND` — never queued or already revoked.

### `await peek() -> PendingInput | None`

Return the pending message without taking it.

### `take_all() -> list[PendingInput]`

Atomically remove the pending message (first) and the legacy backlog (in
order). Called by the strategy's drain; not usually called by user code.

### `push_backlog(content, *, source="peer")`

Queue a legacy `send_to_producer` item for the next drain. Bounded
(`MAX_BACKLOG`) and kept separate from the single pending slot so several
legacy items are not collapsed into one.

### `await request_stop(mode="graceful" | "immediate") -> StopResult`

- `graceful`: arms `wait_to_suspend` on the workflow's declared point,
  waits until the interpreter actually parks, sets the stop flag, then
  resumes. The run ends after wind-down and still commits its context.
  Unavailable specs escalate to `immediate`.
- `immediate`: cancels the turn task; the context is **not** committed.
- If another waiter already owns the stream: `accepted=False`,
  `reason="already_suspending"`.
- Timeout path: cancels this turn's in-flight tool calls once, re-arms once,
  then escalates to `immediate`. The stream is always resumed.

### `await wait_stopped(timeout=None) -> bool`

Wait until the turn finishes.

### `finish()`

Called by `ChatObject` when the turn ends: rejects later offers, releases a
parked waiter and sets the stopped event.

## Data Classes

- `PendingInput` — `id`, `content`, `source`, `metadata`, `created_at`
- `OfferResult` — `handle`, `replaced`, `accepted`, `reason`
- `StopResult` — `accepted`, `mode`, `parked`, `reason`, `latency`
- `InteractionSpec` — `points`, `boundary`; `graceful` is `bool(points)`
- `StopMode`, `RevokeStatus` — string enums

## Example

```python
async with chat.begin():
    result = await chat.interaction.offer(
        "also check the second page", metadata={"channel": "ui"}
    )
    # Withdraw while it is still pending.
    await chat.interaction.revoke(result.handle.id)

    stop = await chat.interaction.request_stop("graceful")
    print(stop.to_public())
```

## Related Documentation

- [Suspend & Resume](../../advanced/suspend.md)
- [Streaming](../../tutorials/streaming.md)
- [ChatObject](ChatObject.md)
