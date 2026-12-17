from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import aiologic
from amrita_sense.logging import logger

from .base import BaseChatManager

if TYPE_CHECKING:
    from .chat_obj_meta import ChatObjectMeta
    from .chat_object import ChatObject

# Retention budget above which a single session is considered to be leaking.
_LEAK_GUARD_MAXITEMS = 10000


@dataclass
class ChatManager(BaseChatManager):
    """Default manager: keeps up to ``maxitems`` finished turns per session.

    Finished turns stay inspectable through :meth:`get_objs` until a later
    turn trims them. The session table itself is bounded by ``max_sessions``:
    once it overflows, the least recently active sessions that have no running
    turn are dropped together with their finished-turn history.
    """

    running_chat_object: dict[str, list[ChatObject]] = field(default_factory=dict)
    running_chat_object_id2map: dict[str, ChatObjectMeta] = field(default_factory=dict)
    max_sessions: int = 1024
    _lock: aiologic.Lock = field(default_factory=aiologic.Lock)

    def clean_obj(self, k: str, maxitems: int = 10) -> bool:
        """Clean up the chat objects stored under ``k``.

        Unfinished turns are always kept; finished ones are trimmed to at most
        ``maxitems``, preserving their original order. The session key is
        removed once nothing is left under it.

        Args:
            k (str): Session ID.
            maxitems (int, optional): Number of finished objects to keep; must
                be non-negative. Defaults to 10.

        Returns:
            bool: Whether anything was removed.
        """
        objs = self.running_chat_object.get(k)
        if objs is None:
            return False
        dropped = [obj for obj in objs if obj.is_done()][maxitems:]
        dropped_ids = {id(obj) for obj in dropped}
        kept = [obj for obj in objs if id(obj) not in dropped_ids]
        if kept:
            self.running_chat_object[k] = kept
        else:
            del self.running_chat_object[k]
        for obj in dropped:
            self.running_chat_object_id2map.pop(obj.stream_id, None)
        return len(kept) != len(objs)

    def get_all_objs(self) -> list[ChatObjectMeta]:
        """
        Get all running chat object metadata

        Returns:
            list[ChatObjectMeta]: List of all running chat object metadata
        """
        return list(self.running_chat_object_id2map.values())

    def get_objs(self, session_id: str) -> list[ChatObject]:
        """
        Get the corresponding list of chat objects based on the session ID

        Returns a copy; mutating it does not affect the manager.

        Args:
            session_id (str): User session ID

        Returns:
            list[ChatObject]: List of chat objects
        """
        return list(self.running_chat_object.get(session_id, ()))

    async def clean_chat_objects(self, maxitems: int = 10) -> None:
        """
        Asynchronously clean up all running chat objects, keeping at most
        ``maxitems`` finished objects per session
        """
        async with self._lock:
            for key in list(
                self.running_chat_object
            ):  # Copy list to avoid state issues.
                self.clean_obj(key, maxitems)

    async def add_chat_object(self, chat_object: ChatObject) -> None:
        """
        Add a new chat object to the running list

        Args:
            chat_object (ChatObject): Chat object instance
        """
        async with self._lock:
            meta = chat_object.get_snapshot()
            self.running_chat_object_id2map[chat_object.stream_id] = meta
            key = chat_object.session_id
            # Re-insert so dict order runs from least to most recently active.
            objs = self.running_chat_object.pop(key, [])
            objs.insert(0, chat_object)
            self.running_chat_object[key] = objs
            self.clean_obj(key)
            self._evict_idle_sessions()

    def _evict_idle_sessions(self) -> None:
        """Drop least recently active sessions that have no running object.

        Must be called with ``self._lock`` held. ``add_chat_object`` re-inserts
        the active key so dict order runs from least to most recently active.
        Running turns are never dropped; if every session is busy the table
        stays over ``max_sessions`` until the next eviction run.
        """
        if len(self.running_chat_object) <= self.max_sessions:
            return
        for k in list(self.running_chat_object):
            if len(self.running_chat_object) <= self.max_sessions:
                break
            if all(obj.is_done() for obj in self.running_chat_object[k]):
                self.clean_obj(k, 0)

    def release(self, chat_object: ChatObject) -> None:
        """
        Handle a finished turn: drop its live snapshot and run a leak guard.
        The finished object itself is kept for inspection until trimmed.
        """
        self.running_chat_object_id2map.pop(chat_object.stream_id, None)
        if self.clean_obj(chat_object.session_id, _LEAK_GUARD_MAXITEMS):
            logger.warning(
                "Detected too many chat objects in session id `%s`! Please check if there are any memory leaks!",
                chat_object.session_id,
            )


chat_manager = ChatManager()
