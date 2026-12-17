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
    turn trims them. Retention is bounded per session only; projects that
    need eviction across sessions should subclass :class:`BaseChatManager`.
    """

    running_chat_object: dict[str, list[ChatObject]] = field(default_factory=dict)
    running_chat_object_id2map: dict[str, ChatObjectMeta] = field(default_factory=dict)
    _lock: aiologic.Lock = field(default_factory=aiologic.Lock)

    def clean_obj(self, k: str, maxitems: int = 10) -> bool:
        """
        Clean up running chat objects under the specified key, keeping only the first maxitems objects,
        removing any excess finished parts

        Args:
            k (str): Session ID
            maxitems (int, optional): Maximum number of objects. Defaults to 10.

        Returns:
            bool: Whether the cleanup was performed
        """
        objs = self.running_chat_object.get(k)
        if objs is not None and len(objs) > maxitems:
            dropped_obj = objs[maxitems:]
            objs = [obj for obj in dropped_obj if not obj.is_done()] + objs[:maxitems]
            dropped_obj = [obj for obj in dropped_obj if obj.is_done()]
            for obj in dropped_obj:
                self.running_chat_object_id2map.pop(obj.stream_id, None)
            self.running_chat_object[k] = objs
            return bool(dropped_obj)
        return False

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
        Asynchronously clean up all running chat objects, limiting the number of objects for each key to no more than 10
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
            self.running_chat_object.setdefault(key, []).insert(0, chat_object)
            self.clean_obj(key)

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
