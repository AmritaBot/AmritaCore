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
    max_sessions: int = 1024
    _lock: aiologic.Lock = field(default_factory=aiologic.Lock)

    def clean_obj(self, k: str, maxitems: int = 10) -> bool:
        """
        Clean up running chat objects under the specified key, keeping only up to
        ``maxitems`` finished ones, removing any excess finished parts

        Args:
            k (str): Session ID
            maxitems (int, optional): Number of finished objects to keep. Defaults to 10.

        Returns:
            bool: Whether the cleanup was successful
        """
        objs = self.running_chat_object.get(k)
        if objs is None:
            return False
        dropped = [obj for obj in objs if obj.is_done()][maxitems:]
        kept = [obj for obj in objs if obj not in dropped]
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
            # Re-insert so dict order runs from least to most recently active.
            objs = self.running_chat_object.pop(key, [])
            objs.insert(0, chat_object)
            self.running_chat_object[key] = objs
            self.clean_obj(key)
            for k in list(self.running_chat_object):
                if len(self.running_chat_object) <= self.max_sessions:
                    break
                if all(obj.is_done() for obj in self.running_chat_object[k]):
                    self.clean_obj(k, 0)


chat_manager = ChatManager()
