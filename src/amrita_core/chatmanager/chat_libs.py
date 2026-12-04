from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import aiologic

if TYPE_CHECKING:
    from .chat_obj_meta import ChatObjectMeta
    from .chat_object import ChatObject


@dataclass
class ChatManager:
    running_chat_object: dict[str, list[ChatObject]] = field(default_factory=dict)
    running_chat_object_id2map: dict[str, ChatObjectMeta] = field(default_factory=dict)
    _lock: aiologic.Lock = field(default_factory=aiologic.Lock)

    def clean_obj(self, k: str, maxitems: int = 0) -> bool:
        """
        Clean up running chat objects under the specified key, keeping only up to
        ``maxitems`` finished ones, removing any excess unfinished parts

        Args:
            k (str): Session ID
            maxitems (int, optional): Number of finished objects to keep. Defaults to 0.

        Returns:
            bool: Whether the cleanup was successful
        """
        objs = self.running_chat_object.get(k)
        if objs is None:
            return False
        live = [obj for obj in objs if not obj.is_done()]
        done = [obj for obj in objs if obj.is_done()]
        kept = live + done[:maxitems]
        if kept:
            self.running_chat_object[k] = kept
        else:
            del self.running_chat_object[k]
        for obj in done[maxitems:]:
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

        Args:
            session_id (str): User session ID

        Returns:
            list[ChatObject]: List of chat objects
        """
        return list(self.running_chat_object.get(session_id, ()))

    async def clean_chat_objects(self, maxitems: int = 0) -> None:
        """
        Asynchronously clean up all running chat objects across all sessions
        """
        async with self._lock:
            for key in list(self.running_chat_object):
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


chat_manager = ChatManager()
