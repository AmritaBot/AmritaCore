"""Protocol boundary for chat object managers.

`ChatObject` only depends on :class:`BaseChatManager`. The default
implementation (:class:`~amrita_core.chatmanager.chat_libs.ChatManager`) is
bound automatically when no manager is supplied, so downstream projects can
plug in their own retention / eviction policy without touching the chat
pipeline.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .chat_obj_meta import ChatObjectMeta
    from .chat_object import ChatObject

__all__ = ["BaseChatManager"]


class BaseChatManager(ABC):
    """Abstract manager that owns the lifecycle of chat turns.

    A manager is free to choose how finished turns are retained (keep-last-N,
    TTL, LRU, drop immediately, ...). The chat pipeline only relies on the
    methods below, never on concrete data structures.
    """

    @abstractmethod
    async def add_chat_object(self, chat_object: ChatObject) -> None:
        """Register a chat object that is about to run.

        Args:
            chat_object: The chat object being started.
        """

    @abstractmethod
    def get_objs(self, session_id: str) -> list[ChatObject]:
        """Return the chat objects known for a session.

        Whether finished turns are included is a policy decision of the
        implementation. Looking up an unknown session must not create state.

        Args:
            session_id: Session identifier.

        Returns:
            List of chat objects for the session, empty if none are known.
        """

    @abstractmethod
    def get_all_objs(self) -> list[ChatObjectMeta]:
        """Return metadata snapshots of all tracked chat objects."""

    @abstractmethod
    def clean_obj(self, k: str, maxitems: int = 10) -> bool:
        """Trim the retained chat objects of one session.

        Args:
            k: Session identifier.
            maxitems: Retention budget of the implementation. Running turns
                must never be dropped.

        Returns:
            Whether anything was removed.
        """

    @abstractmethod
    async def clean_chat_objects(self, maxitems: int = 10) -> None:
        """Trim the retained chat objects of every session."""

    @abstractmethod
    def release(self, chat_object: ChatObject) -> None:
        """Notify the manager that a turn has finished.

        Called from ``ChatObject._entry`` in a ``finally`` block, for both
        normal completion and failures, right after the object is flagged as
        done. Implementations decide what to do with the finished turn: keep
        it for inspection, archive its metadata, or drop it.

        This must stay synchronous and must not raise.

        Args:
            chat_object: The chat object whose turn just finished.
        """
