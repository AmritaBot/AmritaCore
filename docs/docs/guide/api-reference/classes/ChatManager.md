# ChatManager

`ChatManager` manages running `ChatObject` instances, providing cleanup, lookup, and registration functionality.

## Overview

`ChatManager` is the default implementation of `BaseChatManager`. It is a dataclass that maintains two data structures:

- `running_chat_object`: A dictionary mapping session IDs to lists of active `ChatObject` instances
- `running_chat_object_id2map`: A dictionary mapping stream IDs to `ChatObjectMeta` metadata snapshots

The session table is bounded by `max_sessions` (a constructor argument, default `1024`). Once it grows past that limit, the least recently active sessions that have no running turn are dropped, together with their finished-turn history.

A global singleton instance `chat_manager` is available for convenience.

## Attributes

| Attribute                    | Type                          | Description                               |
| ---------------------------- | ----------------------------- | ----------------------------------------- |
| `running_chat_object`        | `dict[str, list[ChatObject]]` | Active chat objects grouped by session ID |
| `running_chat_object_id2map` | `dict[str, ChatObjectMeta]`   | Metadata snapshots keyed by stream ID     |
| `max_sessions`               | `int`                         | Sessions tracked at once (default `1024`) |
| `_lock`                      | `aiologic.Lock`               | Async lock for thread-safe operations     |

## Methods

### `clean_obj(k: str, maxitems: int = 10) -> bool`

Clean up the chat objects stored under the specified key. Unfinished turns are always kept; finished ones are trimmed to at most `maxitems`, preserving their order. The session key is removed once nothing is left under it.

**Parameters:**

- `k` (`str`): Session ID key
- `maxitems` (`int`, optional): Number of finished objects to keep; must be non-negative. Defaults to `10`.

**Returns:** `bool` — `True` if anything was removed, `False` otherwise

### `get_all_objs() -> list[ChatObjectMeta]`

Get metadata for all running chat objects across all sessions.

**Returns:** `list[ChatObjectMeta]` — List of all running chat object metadata snapshots

### `get_objs(session_id: str) -> list[ChatObject]`

Get all active chat objects for a given session ID.

**Parameters:**

- `session_id` (`str`): User session ID

**Returns:** `list[ChatObject]` — List of chat objects for the session

Returns a copy. Finished turns stay listed until a later turn trims them; an unknown session yields an empty list and creates no state.

### `async clean_chat_objects(maxitems: int = 10) -> None`

Asynchronously clean up all running chat objects across all sessions, limiting each session to `maxitems` objects.

**Parameters:**

- `maxitems` (`int`, optional): Maximum number of objects per session. Defaults to `10`.

### `async add_chat_object(chat_object: ChatObject) -> None`

Register a new `ChatObject` instance with the manager. Creates a metadata snapshot and inserts the object at the beginning of the session's list. Beyond `max_sessions` (a constructor argument, default `1024`), the least recently active sessions that have no running object are dropped, together with their finished-turn history.

**Parameters:**

- `chat_object` (`ChatObject`): The chat object instance to register

### `release(chat_object: ChatObject) -> None`

Called by `ChatObject._entry` when a turn finishes, for both normal completion and failures. The default implementation drops the live metadata snapshot and runs a leak guard; the finished object itself stays listed until trimmed.

**Parameters:**

- `chat_object` (`ChatObject`): The chat object whose turn just finished

## Extending the Manager

`ChatObject` only depends on the abstract `BaseChatManager` protocol, not on this class. The global `ChatManager` is bound automatically, and any subclass can be injected per chat object to own retention and eviction policy:

```python
from amrita_core.chatmanager import BaseChatManager, ChatObject


class TtlChatManager(BaseChatManager):
    """Keep finished turns only while their session is still active."""

    ...


chat = ChatObject(..., chat_man=TtlChatManager())
```

`release()` must stay synchronous and must not raise: it runs inside the `finally` block of the chat pipeline.

## Global Instance

A pre-initialized global singleton is available:

```python
from amrita_core.chatmanager import chat_manager

# Use directly
all_objects = chat_manager.get_all_objs()
```
