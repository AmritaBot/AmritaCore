import pytest

from amrita_core.chatmanager import (
    BaseChatManager,
    ChatManager,
    ChatObject,
    chat_manager,
)
from amrita_core.types import ModelPreset

SESSION_ID = "base-protocol-session"


class RecordingManager(BaseChatManager):
    """A manager that retains nothing and only records lifecycle calls.

    It has no ``running_chat_object`` / ``running_chat_object_id2map`` at all,
    so the chat pipeline can only interact with it through the protocol.
    """

    def __init__(self) -> None:
        self.added: list[ChatObject] = []
        self.released: list[ChatObject] = []
        self.clean_budgets: list[int] = []

    async def add_chat_object(self, chat_object: ChatObject) -> None:
        self.added.append(chat_object)

    def get_objs(self, session_id: str) -> list[ChatObject]:
        return [
            obj
            for obj in self.added
            if obj.session_id == session_id and not obj.is_done()
        ]

    def get_all_objs(self) -> list:
        return [obj.get_snapshot() for obj in self.added if not obj.is_done()]

    def clean_obj(self, k: str, maxitems: int = 10) -> bool:
        return False

    async def clean_chat_objects(self, maxitems: int = 10) -> None:
        self.clean_budgets.append(maxitems)

    def release(self, chat_object: ChatObject) -> None:
        self.released.append(chat_object)


def _chat(manager: BaseChatManager | None, middleware=None) -> ChatObject:
    return ChatObject(
        train={"role": "system", "content": "system message"},
        user_input="test input",
        session_id=SESSION_ID,
        preset=ModelPreset(model="gpt-3.5-turbo", name="base", api_key="k"),
        chat_man=manager,
        middleware=middleware,
    )


class TestBaseChatManagerContract:
    def test_base_cannot_be_instantiated(self):
        with pytest.raises(TypeError):
            BaseChatManager()  # type: ignore[abstract]

    def test_default_manager_satisfies_the_protocol(self):
        assert isinstance(chat_manager, BaseChatManager)
        assert isinstance(ChatManager(), BaseChatManager)

    def test_chat_object_binds_to_global_manager_by_default(self):
        chat = _chat(None)
        assert chat._chatman is chat_manager
        assert isinstance(chat._chatman, BaseChatManager)

    def test_falsy_injected_manager_is_not_replaced(self):
        class FalsyManager(RecordingManager):
            def __bool__(self) -> bool:
                return False

        manager = FalsyManager()
        chat = _chat(manager)
        assert chat._chatman is manager
        assert chat._chatman is not chat_manager

    def test_release_is_part_of_the_required_contract(self):
        class AlmostComplete(BaseChatManager):
            async def add_chat_object(self, chat_object: ChatObject) -> None:
                return None

            def get_objs(self, session_id: str) -> list[ChatObject]:
                return []

            def get_all_objs(self) -> list:
                return []

            def clean_obj(self, k: str, maxitems: int = 10) -> bool:
                return False

            async def clean_chat_objects(self, maxitems: int = 10) -> None:
                return None

        with pytest.raises(TypeError):
            AlmostComplete()  # type: ignore[abstract]

    @pytest.mark.asyncio
    async def test_turn_only_touches_the_manager_through_the_protocol(self):
        manager = RecordingManager()

        async def no_work(_chat: ChatObject) -> None:
            return None

        chat = _chat(manager, middleware=no_work)
        chat.begin()
        await chat

        assert manager.added == [chat]
        assert manager.released == [chat]
        assert chat.is_done()

    @pytest.mark.asyncio
    async def test_release_is_called_when_the_turn_fails(self):
        manager = RecordingManager()

        async def boom(_chat: ChatObject) -> None:
            raise RuntimeError("boom")

        chat = _chat(manager, middleware=boom)
        chat.begin()
        with pytest.raises(RuntimeError, match="boom"):
            await chat

        assert chat.is_done()
        assert manager.released == [chat]


class TestDefaultManagerKeepsItsPromises:
    def test_lookup_of_unknown_session_creates_no_state(self):
        manager = ChatManager()
        assert manager.get_objs("never-seen") == []
        assert manager.running_chat_object == {}

    def test_get_objs_returns_a_copy(self):
        manager = ChatManager()
        chat = _chat(manager)
        manager.running_chat_object[SESSION_ID] = [chat]
        manager.get_objs(SESSION_ID).clear()
        assert manager.running_chat_object[SESSION_ID] == [chat]

    def test_clean_obj_reports_false_when_only_running_turns_exceed_the_budget(self):
        manager = ChatManager()
        running = [_chat(manager) for _ in range(3)]
        manager.running_chat_object[SESSION_ID] = list(running)

        assert manager.clean_obj(SESSION_ID, 1) is False
        # main's algorithm may reorder running turns; only the set matters here.
        assert set(map(id, manager.running_chat_object[SESSION_ID])) == set(
            map(id, running)
        )

    def test_release_drops_live_snapshot_but_keeps_the_finished_turn(self):
        manager = ChatManager()
        chat = _chat(manager)
        chat._is_done = True
        manager.running_chat_object[SESSION_ID] = [chat]
        manager.running_chat_object_id2map[chat.stream_id] = chat.get_snapshot()

        manager.release(chat)

        assert chat.stream_id not in manager.running_chat_object_id2map
        assert chat in manager.get_objs(SESSION_ID)
