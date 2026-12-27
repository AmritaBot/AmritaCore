"""Session-level interaction: offer/revoke, draining and stop semantics."""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import MagicMock

import pytest
from amrita_sense.streaming import SuspendObjectStream

from amrita_core.agent.context import StrategyContext
from amrita_core.builtins.agent.react_base import TOOL_CANCELLED_NOTICE
from amrita_core.builtins.agent.react_comm import ReActAgentStrategy
from amrita_core.chatmanager import ChatObject
from amrita_core.config import AmritaConfig, FunctionConfig, LLMConfig
from amrita_core.contents import MessageWithMetadata
from amrita_core.contexts import InteractionState
from amrita_core.enums import SuspendEnum
from amrita_core.interaction import (
    InteractionInbox,
    InteractionMetadata,
    InteractionSpec,
    RevokeStatus,
    StopMode,
)
from amrita_core.types import (
    Function,
    Message,
    ModelPreset,
    SendMessageWrap,
    ToolCall,
)
from amrita_core.types.content import TextContent

pytestmark = pytest.mark.asyncio


def build_strategy() -> ReActAgentStrategy:
    config = AmritaConfig()
    config.function_config = FunctionConfig()
    config.llm = LLMConfig()

    chat_obj = MagicMock(spec=ChatObject)
    chat_obj.session_id = "test-session"
    chat_obj.preset = ModelPreset(
        model="test-model", name="default-preset", api_key="fake-key"
    )
    chat_obj.config = config
    chat_obj.io_stream = SuspendObjectStream()
    chat_obj.usage = None
    chat_obj._di_interaction = InteractionState(
        inbox=InteractionInbox(chat_obj.io_stream, session_id="test-session")
    )

    train_msg = Message(role="system", content="system")
    user_msg = Message(role="user", content="input")
    ctx = StrategyContext(
        user_input="input",
        original_context=SendMessageWrap(
            train=train_msg, memory=[user_msg], user_query=user_msg
        ),
        chat_object=chat_obj,
        io_stream=chat_obj.io_stream,
    )
    st = ReActAgentStrategy(ctx)
    st.tools_manager = MagicMock()
    st.tools_manager.tools_meta = MagicMock(return_value={})
    return st


class TestInteractionNotices:
    async def test_consumed_reports_inserted_payload(self):
        strategy = build_strategy()
        inbox = strategy.inbox
        assert inbox is not None
        stream = strategy.io_stream
        parts = [TextContent(text="follow-up")]
        result = await inbox.offer(
            parts, source="ui", metadata={"key": 12}, send_notice=True
        )
        await strategy.drain_inbox()
        await strategy.aclose_peer_input()
        await inbox.flush_notices()
        await stream.set_queue_done()
        chunks = [chunk async for chunk in stream.get_response_generator()]
        assert len(chunks) == 2
        offered, consumed = chunks
        for chunk in chunks:
            assert isinstance(chunk, MessageWithMetadata)
            assert chunk.content == ""
            meta = cast(InteractionMetadata, chunk.metadata)
            assert meta["type"] == "interaction"
            assert meta["id"] == result.handle.id
            assert meta["source"] == "ui"
            assert meta["metadata"] == {"key": 12}
            assert meta["created_at"] == result.handle.created_at
        assert offered.metadata["extra_type"] == "offered"
        assert offered.metadata["content"] == parts
        assert consumed.metadata["extra_type"] == "consumed"
        assert consumed.metadata["consumed_at"] is not None
        inserted = strategy.ctx.message.unwrap(exclude_system=True)[-1]
        assert isinstance(inserted, Message)
        assert consumed.metadata["content"] == inserted.content
        assert consumed.metadata["content"] is not inserted.content
        assert "send_notice" not in (inserted.interaction_metadata or {})

    async def test_opt_in_is_per_input(self):
        notices = []

        async def receive(chunk):
            notices.append((chunk.metadata["extra_type"], chunk.metadata["content"]))

        inbox = InteractionInbox(SuspendObjectStream(callback=receive))
        await inbox.offer("private")
        await inbox.offer("first", send_notice=True)
        await inbox.offer("also private")
        second = await inbox.offer("second", send_notice=True)
        await inbox.revoke(second.handle.id)
        await inbox.revoke(second.handle.id)
        await inbox.offer("silent")
        (item,) = inbox.take_all()
        inbox.notify_consumed(item, item.content)
        inbox.finish()
        assert not (await inbox.offer("rejected", send_notice=True)).accepted
        await inbox.flush_notices()
        assert notices == [
            ("offered", "first"),
            ("replaced", "first"),
            ("offered", "second"),
            ("revoked", "second"),
        ]

    async def test_callback_can_offer_and_failure_does_not_stop_delivery(self):
        events = []

        async def callback(chunk: Any) -> None:
            if isinstance(chunk, str):
                result = await inbox.offer(42, send_notice=True)
                assert result.accepted
                return
            events.append(chunk.metadata["content"])
            if len(events) == 1:
                raise RuntimeError("consumer failed")

        stream = SuspendObjectStream(callback=callback)
        inbox = InteractionInbox(stream)
        await asyncio.wait_for(stream.yield_response("start"), timeout=1)
        (item,) = inbox.take_all()
        inbox.notify_consumed(item, "42")
        await inbox.flush_notices()
        assert events == [42, "42"]

    async def test_opted_in_metadata_is_snapshotted(self):
        notices = []

        async def callback(chunk: MessageWithMetadata) -> None:
            notices.append(cast(InteractionMetadata, chunk.metadata))

        inbox = InteractionInbox(SuspendObjectStream(callback=callback))
        caller_metadata = {"nested": {"value": 1}}
        result = await inbox.offer("input", metadata=caller_metadata, send_notice=True)
        caller_metadata["nested"]["value"] = 2
        (item,) = inbox.take_all()
        assert item is result.handle
        assert item.context_metadata()["nested"] == {"value": 1}
        inbox.notify_consumed(item, item.content)
        await inbox.flush_notices()
        assert [notice["metadata"] for notice in notices] == [
            {"nested": {"value": 1}},
            {"nested": {"value": 1}},
        ]

    async def test_consumed_notice_uses_transformed_input(self):
        strategy = build_strategy()
        inbox = strategy.inbox
        assert inbox is not None
        offered = await inbox.offer(42, send_notice=True)
        await strategy.drain_inbox()
        await strategy.aclose_peer_input()
        await inbox.flush_notices()
        await strategy.io_stream.set_queue_done()
        chunks = [chunk async for chunk in strategy.io_stream.get_response_generator()]
        assert len(chunks) == 2
        assert isinstance(chunks[0], MessageWithMetadata)
        assert isinstance(chunks[1], MessageWithMetadata)
        assert cast(InteractionMetadata, chunks[0].metadata)["content"] == 42
        assert cast(InteractionMetadata, chunks[1].metadata)["content"] == "42"
        assert cast(InteractionMetadata, chunks[1].metadata)["id"] == offered.handle.id

    async def test_termination_during_notice_flush_releases_chat(self):
        callback_started = asyncio.Event()
        release_callback = asyncio.Event()

        async def callback(chunk: MessageWithMetadata) -> None:
            callback_started.set()
            await release_callback.wait()

        chat = ChatObject(
            train={"role": "system", "content": "system"},
            user_input="hello",
            session_id="notice-cancellation-test",
            config=AmritaConfig(),
            middleware=lambda obj: obj.interaction.offer("notice", send_notice=True),
            io_stream=SuspendObjectStream(callback=callback),
        )
        chat.begin()
        await asyncio.wait_for(callback_started.wait(), 1)
        chat.terminate()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(chat, 3)
        assert chat.io_stream._queue_done
        assert chat.stream_id not in [
            obj.stream_id for obj in chat._chatman.get_all_objs()
        ]

    async def test_chat_flushes_before_eof(self):
        async def middleware(chat: ChatObject) -> None:
            await chat.interaction.offer("last", send_notice=True)

        chat = ChatObject(
            train={"role": "system", "content": "system"},
            user_input="hello",
            session_id="notice-test",
            config=AmritaConfig(),
            middleware=middleware,
        )
        chat.begin()
        chunks = [chunk async for chunk in chat.io_stream.get_response_generator()]
        await chat
        assert len(chunks) == 1
        assert isinstance(chunks[0], MessageWithMetadata)
        assert chunks[0].metadata["extra_type"] == "offered"


class TestOfferRevoke:
    async def test_offer_replaces_and_returns_previous(self):
        inbox = InteractionInbox(SuspendObjectStream())
        first = await inbox.offer("first")
        second = await inbox.offer("second")

        assert first.accepted
        assert second.accepted
        assert second.replaced is not None
        assert second.replaced.id == first.handle.id
        pending = await inbox.peek()
        assert pending is not None
        assert pending.content == "second"

    async def test_revoke_three_states(self):
        inbox = InteractionInbox(SuspendObjectStream())
        offered = await inbox.offer("hello")

        assert await inbox.revoke("missing") is RevokeStatus.NOT_FOUND
        assert await inbox.revoke(offered.handle.id) is RevokeStatus.REVOKED
        assert await inbox.revoke(offered.handle.id) is RevokeStatus.NOT_FOUND

        taken = await inbox.offer("take me")
        inbox.take_all()
        assert await inbox.revoke(taken.handle.id) is RevokeStatus.TOO_LATE

    async def test_take_all_prefers_pending_then_backlog(self):
        inbox = InteractionInbox(SuspendObjectStream())
        inbox.push_backlog("older")
        await inbox.offer("newer")
        inbox.push_backlog("older-2")

        assert [item.content for item in inbox.take_all()] == [
            "newer",
            "older",
            "older-2",
        ]
        assert inbox.take_all() == []

    async def test_offer_after_finish_is_rejected(self):
        inbox = InteractionInbox(SuspendObjectStream())
        inbox.finish()

        result = await inbox.offer("late")
        assert result.accepted is False
        assert result.reason == "no_active_run"
        assert inbox.has_pending() is False


class TestMetadata:
    async def test_metadata_is_excluded_from_serialization(self):
        message = Message(
            role="user",
            content="plain",
            interaction_metadata={"source": "user", "x": 1},
        )
        dumped = message.model_dump()
        assert "interaction_metadata" not in dumped
        assert "interaction_metadata" not in message.model_dump_json()


class TestStop:
    async def test_no_active_run_is_reported(self):
        inbox = InteractionInbox(
            SuspendObjectStream(), is_active=lambda: False, cancel_turn=lambda: False
        )
        result = await inbox.request_stop(StopMode.IMMEDIATE)
        assert result.accepted is False
        assert result.reason == "no_active_run"

    async def test_graceful_without_point_escalates_to_immediate(self):
        cancelled = []

        def cancel_turn() -> bool:
            cancelled.append(True)
            return True

        inbox = InteractionInbox(
            SuspendObjectStream(), is_active=lambda: True, cancel_turn=cancel_turn
        )
        result = await inbox.request_stop(StopMode.GRACEFUL)

        assert result.accepted is True
        assert result.mode is StopMode.IMMEDIATE
        assert result.reason == "no_graceful_point"
        assert cancelled == [True]
        assert inbox.stop_requested is True

    async def test_graceful_parks_before_setting_the_flag(self):
        stream = SuspendObjectStream()
        cancel_turn = MagicMock(return_value=True)
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            is_active=lambda: True,
            cancel_turn=cancel_turn,
        )

        stop_task = asyncio.create_task(inbox.request_stop(StopMode.GRACEFUL))
        for _ in range(200):
            if stream._suspend_tags == (SuspendEnum.STEP_BOUNDARY.value,):
                break
            await asyncio.sleep(0)
        assert stream._suspend_tags == (SuspendEnum.STEP_BOUNDARY.value,)
        # The flag is only set once the interpreter reaches the point.
        assert inbox.stop_requested is False

        parked = await stream._wait_for_continue(SuspendEnum.STEP_BOUNDARY.value)
        assert parked is True
        result = await asyncio.wait_for(stop_task, 2)

        assert result.accepted is True
        assert result.parked is True
        assert inbox.stop_requested is True
        cancel_turn.assert_not_called()

    async def test_graceful_timeout_escalates_and_resumes(self):
        stream = SuspendObjectStream()
        cancelled = MagicMock(return_value=0)
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=("never.reached",)),
            graceful_timeout=0.01,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        result = await inbox.request_stop(StopMode.GRACEFUL)

        assert result.accepted is True
        assert result.mode is StopMode.IMMEDIATE
        assert result.reason == "graceful_timeout"
        # The timeout must release the stream: a later wait cannot block.
        assert await stream._wait_for_continue("never.reached") is False
        cancelled.assert_not_called()  # no in-flight tools were registered

    async def test_graceful_timeout_cancels_in_flight_tools_once(self):
        stream = SuspendObjectStream()
        cancel_in_flight = MagicMock(return_value=2)
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=("never.reached",)),
            graceful_timeout=0.01,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        inbox.attach_cancel_in_flight(cancel_in_flight)

        result = await inbox.request_stop(StopMode.GRACEFUL)

        assert result.mode is StopMode.IMMEDIATE
        assert cancel_in_flight.call_count == 1

    async def test_graceful_reports_existing_suspension(self):
        stream = SuspendObjectStream()
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            graceful_timeout=0.05,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        blocker = asyncio.create_task(
            stream.wait_to_suspend("host.own.point", timeout=5)
        )
        await asyncio.sleep(0)
        try:
            result = await inbox.request_stop(StopMode.GRACEFUL)
        finally:
            blocker.cancel()
            await asyncio.gather(blocker, return_exceptions=True)

        assert result.accepted is False
        assert result.reason == "already_suspending"

    async def test_immediate_cancels_turn(self):
        cancel_turn = MagicMock(return_value=True)
        inbox = InteractionInbox(
            SuspendObjectStream(), is_active=lambda: True, cancel_turn=cancel_turn
        )
        result = await inbox.request_stop(StopMode.IMMEDIATE)

        assert result.accepted is True
        assert result.mode is StopMode.IMMEDIATE
        assert inbox.stop_requested is True
        cancel_turn.assert_called_once()

    async def test_finish_releases_waiters_and_wait_stopped(self):
        inbox = InteractionInbox(SuspendObjectStream())
        assert await inbox.wait_stopped(timeout=0.01) is False
        inbox.finish()
        assert await inbox.wait_stopped(timeout=0.1) is True
        assert inbox.finished is True


class TestChatObjectWiring:
    async def test_interaction_spec_and_lifecycle(self):
        async def middleware(chat: ChatObject) -> None:
            await asyncio.sleep(0.02)

        chat = ChatObject(
            train={"role": "system", "content": "system"},
            user_input="hello",
            session_id="s1",
            config=AmritaConfig(),
            middleware=middleware,
        )
        assert chat.interaction.spec == InteractionSpec()
        assert chat.interaction.spec.graceful is False

        chat.begin()
        result = await chat.interaction.offer("mid-turn")
        assert result.accepted is True
        await chat

        late = await chat.interaction.offer("after end")
        assert late.accepted is False

    async def test_immediate_stop_cancels_turn(self):
        async def middleware(chat: ChatObject) -> None:
            await asyncio.sleep(30)

        chat = ChatObject(
            train={"role": "system", "content": "system"},
            user_input="hello",
            session_id="s2",
            config=AmritaConfig(),
            middleware=middleware,
        )
        chat.begin()
        await asyncio.sleep(0.01)

        stop = await chat.interaction.request_stop(StopMode.IMMEDIATE)
        assert stop.accepted is True
        with pytest.raises(asyncio.CancelledError):
            await chat


class TestToolCancellation:
    async def test_cancelled_and_queued_calls_get_notices(self):
        strategy = build_strategy()
        strategy.config.function_config.agent_tool_parallel_limit = 1

        started = asyncio.Event()

        async def exec_one(tc: ToolCall):
            started.set()
            await asyncio.sleep(30)
            return tc, "done", None

        tool_calls = [
            ToolCall(id="1", function=Function(name="x", arguments="{}")),
            ToolCall(id="2", function=Function(name="y", arguments="{}")),
        ]
        results: list = [None, None]
        pool = asyncio.create_task(
            strategy._run_tool_pool(exec_one, tool_calls, [0, 1], results)
        )
        await asyncio.wait_for(started.wait(), 1)

        assert strategy.cancel_in_flight("stop") == 1
        await asyncio.wait_for(pool, 2)

        assert results[0][1] == TOOL_CANCELLED_NOTICE
        assert results[1][1] == TOOL_CANCELLED_NOTICE
        assert strategy._in_flight_tasks == set()


class TestStepBoundary:
    async def test_inbox_predicate_and_drain_node(self):
        from amrita_core.components.step_nodes import INBOX_PENDING, STEP_INBOX_DRAIN
        from amrita_core.contexts import AgentLoopState

        strategy = build_strategy()
        loop = AgentLoopState(strategy=strategy)
        assert INBOX_PENDING(loop) is False
        inbox = strategy.inbox
        assert inbox is not None

        await inbox.offer("between rounds")
        assert INBOX_PENDING(loop) is True

        await STEP_INBOX_DRAIN(loop)
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assert msgs[-1].content == "between rounds"
        assert INBOX_PENDING(loop) is False

    async def test_iter_cond_stops_on_external_stop(self):
        from amrita_core.builtins.agent.state import AgentRunState
        from amrita_core.components.react import iter_cond
        from amrita_core.contexts import AbilityState, AgentLoopState

        strategy = build_strategy()
        loop = AgentLoopState(strategy=strategy, run_state=AgentRunState())
        ab = AbilityState(config=strategy.config, slot=MagicMock())

        assert await iter_cond(loop, ab) is True
        inbox = strategy.inbox
        assert inbox is not None

        await inbox.request_stop(StopMode.IMMEDIATE)
        assert await iter_cond(loop, ab) is False

    async def test_immediate_wins_over_graceful(self):
        stream = SuspendObjectStream()
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            graceful_timeout=5,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        graceful = asyncio.create_task(inbox.request_stop(StopMode.GRACEFUL))
        for _ in range(200):
            if stream._suspend_tags == (SuspendEnum.STEP_BOUNDARY.value,):
                break
            await asyncio.sleep(0)

        immediate = await inbox.request_stop(StopMode.IMMEDIATE)
        result = await asyncio.wait_for(graceful, 2)

        assert immediate.accepted is True
        assert result.mode is StopMode.IMMEDIATE
        assert result.reason == "superseded"


class TestStepBoundaryPark:
    async def test_graceful_stop_parks_iter_cond_and_skips_round(self):
        from types import SimpleNamespace

        from amrita_sense import Node, NodeCompose, WorkflowInterpreter
        from amrita_sense.instructions.native import NATIVE_WHILE

        from amrita_core.builtins.agent.state import AgentRunState
        from amrita_core.components.react import iter_cond
        from amrita_core.contexts import AbilityState, AgentLoopState

        stream = SuspendObjectStream()
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            graceful_timeout=2,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        loop = AgentLoopState(
            strategy=cast(Any, SimpleNamespace(inbox=inbox)),
            run_state=AgentRunState(),
        )
        ab = AbilityState(config=AmritaConfig(), slot=MagicMock())
        rounds: list[int] = []

        @Node()
        async def body() -> None:
            rounds.append(1)

        graph = NodeCompose(NATIVE_WHILE(iter_cond).ACTION(body)).render()
        intp = WorkflowInterpreter(graph, stream, extra_args=(loop, ab))

        stop = asyncio.create_task(inbox.request_stop(StopMode.GRACEFUL))
        for _ in range(200):
            if stream._suspend_tags == (SuspendEnum.STEP_BOUNDARY.value,):
                break
            await asyncio.sleep(0)

        run = asyncio.create_task(intp.run())
        result = await asyncio.wait_for(stop, 3)
        await asyncio.wait_for(run, 3)

        # Parked before the condition ran; stop flag ended the loop without another round.
        assert result.parked is True
        assert rounds == []

    async def test_custom_interaction_spec(self):
        spec = InteractionSpec(points=("custom.boundary",), boundary="custom")
        chat = ChatObject(
            train={"role": "system", "content": "system"},
            user_input="hello",
            session_id="s3",
            config=AmritaConfig(),
            interaction_spec=spec,
        )
        assert chat.interaction.spec == spec
        assert chat.interaction.spec.graceful is True

    async def test_legacy_single_execute_drains_before_request(self):
        from unittest.mock import AsyncMock

        from amrita_core.types import UniResponse

        strategy = build_strategy()
        strategy.tools = [MagicMock()]
        strategy._model_round = AsyncMock(
            return_value=UniResponse(role="assistant", content="ok", tool_calls=None)
        )
        inbox = strategy.inbox
        assert inbox is not None
        await inbox.offer("visible before this round")

        result = await strategy.single_execute()

        assert result is False
        call = strategy._model_round.await_args
        assert call is not None
        messages = call.args[0]
        assert messages[-1].content == "visible before this round"
        assert messages[-1].interaction_metadata is not None


class TestLegacyPeerReader:
    async def test_push_survives_multiple_drains(self):
        """A drained stream must stay writable; the old 1 ms poll closed it."""
        strategy = build_strategy()
        stream = strategy.io_stream
        inbox = strategy.inbox
        assert inbox is not None

        await stream.send_to_producer("first")
        await strategy.drain_inbox()

        # Regression: cancelling __anext__ used to close the stream and break the second push.
        await stream.send_to_producer("second")
        await asyncio.sleep(0.01)
        await strategy.drain_inbox()

        messages = strategy.ctx.message.unwrap(exclude_system=True)
        pushed = [
            m.content
            for m in messages
            if isinstance(m.content, str) and m.content in {"first", "second"}
        ]
        assert pushed == ["first", "second"]

    async def test_close_releases_reader_and_stream(self):
        from amrita_sense.exceptions import StreamStateError

        strategy = build_strategy()
        stream = strategy.io_stream
        await stream.send_to_producer("x")
        await strategy.drain_inbox()

        reader = strategy._peer_reader
        assert reader is not None
        assert not reader.done()

        await strategy.aclose_peer_input()

        assert strategy._peer_reader is None
        assert reader.done()
        # The reverse stream is now closed deliberately, not left broken.
        with pytest.raises(StreamStateError):
            await stream.send_to_producer("late")


class TestReviewRegressions:
    async def test_revoke_returns_too_late_for_earlier_taken_messages(self):
        inbox = InteractionInbox(SuspendObjectStream())
        first = await inbox.offer("first")
        inbox.take_all()
        second = await inbox.offer("second")
        inbox.take_all()

        assert await inbox.revoke(first.handle.id) is RevokeStatus.TOO_LATE
        assert await inbox.revoke(second.handle.id) is RevokeStatus.TOO_LATE

    async def test_graceful_stop_does_not_block_offer_or_second_stop(self):
        stream = SuspendObjectStream()
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            graceful_timeout=5.0,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        stop_task = asyncio.create_task(inbox.request_stop(StopMode.GRACEFUL))
        for _ in range(200):
            if stream._suspend_tags == (SuspendEnum.STEP_BOUNDARY.value,):
                break
            await asyncio.sleep(0)

        try:
            offer_res = await asyncio.wait_for(inbox.offer("late"), timeout=0.5)
            assert offer_res.accepted is False
            assert offer_res.reason == "stopping"

            second_stop = await asyncio.wait_for(
                inbox.request_stop(StopMode.GRACEFUL), timeout=0.5
            )
            assert second_stop.accepted is False
            assert second_stop.reason == "already_stopping"
        finally:
            inbox.finish()
            await asyncio.wait_for(stop_task, timeout=1.0)

    async def test_graceful_conflict_preserves_host_suspension(self):
        stream = SuspendObjectStream()
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
            graceful_timeout=0.05,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        blocker = asyncio.create_task(
            stream.wait_to_suspend("host.own.point", timeout=5)
        )
        await asyncio.sleep(0)
        try:
            result = await inbox.request_stop(StopMode.GRACEFUL)
            assert result.accepted is False
            assert result.reason == "already_suspending"
            assert inbox.stop_mode is None
            await asyncio.sleep(0)
            assert not blocker.done()
            assert stream._suspend_tags == ("host.own.point",)
        finally:
            blocker.cancel()
            await asyncio.gather(blocker, return_exceptions=True)

    async def test_immediate_stop_is_idempotent(self):
        cancel_turn = MagicMock(return_value=True)
        cancel_in_flight = MagicMock(return_value=1)
        inbox = InteractionInbox(
            SuspendObjectStream(), is_active=lambda: True, cancel_turn=cancel_turn
        )
        inbox.attach_cancel_in_flight(cancel_in_flight)

        first = await inbox.request_stop(StopMode.IMMEDIATE)
        second = await inbox.request_stop(StopMode.IMMEDIATE)

        assert first.accepted is True
        assert second.accepted is False
        assert second.reason == "already_stopping"
        cancel_turn.assert_called_once()
        cancel_in_flight.assert_called_once()

    async def test_graceful_timeout_budget_shared_across_phases(self):
        stream = SuspendObjectStream()
        recorded_timeouts: list[float] = []
        orig_wait = stream.wait_to_suspend

        async def spy_wait(*tags: str, timeout: float | None = None) -> None:
            if timeout is not None:
                recorded_timeouts.append(timeout)
            await orig_wait(*tags, timeout=timeout)

        stream.wait_to_suspend = spy_wait  # type: ignore[method-assign]
        cancel_in_flight = MagicMock(return_value=1)
        inbox = InteractionInbox(
            stream,
            spec=InteractionSpec(points=("never.reached",)),
            graceful_timeout=0.04,
            is_active=lambda: True,
            cancel_turn=lambda: True,
        )
        inbox.attach_cancel_in_flight(cancel_in_flight)

        result = await inbox.request_stop(StopMode.GRACEFUL)
        assert result.mode is StopMode.IMMEDIATE
        assert result.reason == "graceful_timeout"
        assert len(recorded_timeouts) == 2
        assert sum(recorded_timeouts) <= 0.04 + 1e-6
