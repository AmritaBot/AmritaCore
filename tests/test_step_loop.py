"""Tests for the native step-loop (NATIVE instruction set) built-in ReAct.

Covers:
- ``AgentRunState`` semantics (begin_step, stall detection, DAG readiness).
- Step lifecycle hooks (intro_step / leave_step) on ReActAgentStrategy.
- Stall detection -> give-up prompt injection (once per Step).
- ``_summarize_step`` degradation path.
- ``_handle_update_step`` plan revisions.
- ``STEP_REACT_BLOCK`` / ``STEP_BODY`` NATIVE rendering.
"""

import pytest

from amrita_core.agent.context import StrategyContext
from amrita_core.builtins.agent.state import (
    AgentRunState,
    DAGNode,
    DecomposeDecision,
    StepSummary,
    TokenBudget,
)
from amrita_core.builtins.workflows import STEP_BODY, STEP_REACT_BLOCK
from amrita_core.config import AmritaConfig, FunctionConfig, LLMConfig
from amrita_core.types import Function, Message, ModelPreset, SendMessageWrap

# AgentRunState


class TestAgentRunState:
    def test_begin_step_resets_per_step_state(self):
        rs = AgentRunState()
        rs.begin_step("execute")
        assert rs.step_index == 1
        assert rs.current_phase == "execute"
        assert rs.step_tool_signatures == []
        assert rs.stall_injected is False

    def test_stall_detection_identical_signatures(self):
        rs = AgentRunState()
        rs.begin_step("execute")
        for _ in range(3):
            rs.record_tool_call("search(123)")
        assert rs.is_stalled(3) is True
        assert rs.is_stalled(4) is False

    def test_stall_detection_mixed_signatures(self):
        rs = AgentRunState()
        rs.begin_step("execute")
        rs.record_tool_call("search(1)")
        rs.record_tool_call("search(2)")
        rs.record_tool_call("search(1)")
        assert rs.is_stalled(3) is False

    def test_would_stall_pre_execution(self):
        """would_stall predicts the stall *before* the call is recorded."""
        rs = AgentRunState()
        rs.begin_step("execute")
        trigger = 3
        # 0 recorded -> no stall possible.
        assert rs.would_stall("search(1)", trigger) is False
        rs.record_tool_call("search(1)")
        # 1 recorded -> still below trigger-1 window.
        assert rs.would_stall("search(1)", trigger) is False
        rs.record_tool_call("search(1)")
        # 2 recorded (= trigger-1) and all identical -> recording a 3rd identical signature would trip the detector.
        assert rs.would_stall("search(1)", trigger) is True
        # A different signature does not trip it.
        assert rs.would_stall("search(2)", trigger) is False
        # Threshold 1 never cancels (no window to compare).
        assert rs.would_stall("search(1)", 1) is False

    def test_would_stall_interleaved_not_cancelled(self):
        """read -> edit -> read pattern must NOT be cancelled."""
        rs = AgentRunState()
        rs.begin_step("execute")
        rs.record_tool_call("read(a)")
        rs.record_tool_call("edit(a)")
        # Only the last trigger-1 entries matter: ["edit(a)"] ≠ "read(a)".
        assert rs.would_stall("read(a)", 3) is False
        # But read -> read -> read is.
        rs2 = AgentRunState()
        rs2.begin_step("execute")
        rs2.record_tool_call("read(a)")
        rs2.record_tool_call("read(a)")
        assert rs2.would_stall("read(a)", 3) is True

    def test_dag_readiness(self):
        rs = AgentRunState()
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=[]),
            DAGNode(id="b", description="second", depends_on=["a"]),
            DAGNode(id="c", description="third", depends_on=["a", "b"]),
        ]
        # Only 'a' is ready initially.
        assert rs.next_ready_node() is not None
        assert rs.next_ready_node().id == "a"  # type: ignore[union-attr]

        rs.current_step_id = "a"
        rs.complete_current_node()
        assert rs.next_ready_node().id == "b"  # type: ignore[union-attr]

        rs.current_step_id = "b"
        rs.complete_current_node()
        assert rs.next_ready_node().id == "c"  # type: ignore[union-attr]

        rs.current_step_id = "c"
        rs.complete_current_node()
        assert rs.next_ready_node() is None
        assert rs.all_plan_done() is True

    def test_simple_mode_no_plan(self):
        rs = AgentRunState()
        rs.simple_mode = True
        assert rs.plan is None
        assert rs.all_plan_done() is True

    def test_token_budget_update(self):
        budget = TokenBudget()
        usage = type(
            "U", (), {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        )()
        budget.update(usage)  # pyright: ignore[reportArgumentType]
        assert budget.prompt_tokens == 10
        assert budget.completion_tokens == 5
        assert budget.total_tokens == 15
        budget.update(None)  # no-op
        assert budget.prompt_tokens == 10

    def test_decompose_decision_and_summary_models(self):
        d = DecomposeDecision(needs_decomposition=True, dag=[DAGNode(id="s1")])
        assert d.needs_decomposition is True
        s = StepSummary(verb="Reviewed", object="codebase")
        assert s.verb == "Reviewed"
        assert s.object == "codebase"


# NATIVE workflow rendering


class TestNativeWorkflowRender:
    def test_step_body_renders(self):
        rendered = STEP_BODY.render()
        assert len(rendered) > 0

    def test_step_react_block_renders(self):
        rendered = STEP_REACT_BLOCK.render()
        assert len(rendered) > 0

    def test_native_loop_executes_once(self):
        """Minimal NATIVE_DO smoke test: condition False -> body runs once."""
        from amrita_sense.instructions.native import NATIVE_DO
        from amrita_sense.node import Node
        from amrita_sense.runtime.workflow import WorkflowInterpreter

        @Node()
        def cond() -> bool:
            return False

        @Node()
        def body() -> str:
            return "exec"

        rendered = NATIVE_DO(body).WHILE(cond).extract().render()
        results = []

        async def main():
            interp = WorkflowInterpreter(rendered)
            async for r in interp.run_step_by():
                results.append(r)

        import asyncio

        asyncio.run(main())
        assert "exec" in results


# Strategy-level step lifecycle (ReActAgentStrategy)


@pytest.fixture
def strategy():
    from unittest.mock import AsyncMock, MagicMock

    from amrita_core.builtins.agent.react_comm import ReActAgentStrategy
    from amrita_core.chatmanager import ChatObject

    config = AmritaConfig()
    config.function_config = FunctionConfig()
    config.llm = LLMConfig()
    config.builtin.loop_reasoning_trigger = 2

    chat_obj = MagicMock(spec=ChatObject)
    chat_obj.session_id = "test-session"
    chat_obj.preset = ModelPreset(
        model="test-model", name="default-preset", api_key="fake-key"
    )
    chat_obj.config = config
    chat_obj.io_stream = MagicMock()
    chat_obj.io_stream.yield_response = AsyncMock()
    chat_obj.io_stream.set_queue_done = AsyncMock()
    chat_obj.usage = None

    train_msg = Message(role="system", content="Test system message")
    user_msg = Message(role="user", content="test user input")
    original_context = SendMessageWrap(
        train=train_msg,
        memory=[user_msg],
        user_query=user_msg,
    )
    ctx = StrategyContext(
        user_input="test user input",
        original_context=original_context,
        chat_object=chat_obj,
    )
    st = ReActAgentStrategy(ctx)
    st.tools_manager = MagicMock()
    st.tools_manager.tools_meta = MagicMock(return_value={})
    return st


class TestStrategyStepLifecycle:
    def test_intro_step_advances_state(self, strategy):
        # Node-driven: in simple mode intro_step uses the implicit "execute" Step regardless of the phase argument.
        asyncio_run(strategy.intro_step("analyze"))
        rs = strategy.run_state
        assert rs is not None
        assert rs.step_index == 1
        assert rs.current_phase == "execute"

    def test_intro_step_node_driven(self, strategy):
        """Plan mode: intro_step picks the next ready DAG node (topological)."""
        rs = strategy.init_run_state()
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=[]),
            DAGNode(id="b", description="second", depends_on=["a"]),
        ]
        asyncio_run(strategy.intro_step("node"))
        assert rs.step_index == 1
        assert rs.current_phase == "a"
        assert rs.current_step_id == "a"

        # Complete node a; next intro picks b.
        rs.complete_current_node()
        asyncio_run(strategy.intro_step("node"))
        assert rs.step_index == 2
        assert rs.current_phase == "b"
        assert rs.current_step_id == "b"

    def test_plan_status_snapshot_carries_dependencies(self, strategy):
        """The snapshot must show each node's ``depends_on`` edges."""
        rs = strategy.init_run_state()
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=[]),
            DAGNode(id="b", description="second", depends_on=["a"]),
            DAGNode(id="c", description="third", depends_on=["a", "b"]),
        ]
        strategy._inject_plan_status()
        content = strategy.ctx.message.end_messages[-1].content
        assert "- a [pending]: first" in content
        assert "- b [pending] (after: a): second" in content
        assert "- c [pending] (after: a, b): third" in content

    def test_replan_rewiring_edges_refreshes_the_snapshot(self, strategy):
        """Rewiring only the edges must not be mistaken for 'no change'."""
        rs = strategy.init_run_state()
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=[]),
            DAGNode(id="b", description="second", depends_on=["a"]),
        ]
        strategy._inject_plan_status()
        assert len(strategy.ctx.message.end_messages) == 1

        # Same ids and descriptions, different edges: a now depends on b.
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=["b"]),
            DAGNode(id="b", description="second", depends_on=[]),
        ]
        strategy._inject_plan_status()
        assert len(strategy.ctx.message.end_messages) == 2
        assert "(after: b): first" in strategy.ctx.message.end_messages[-1].content

    def test_plan_status_is_injected_once_when_unchanged(self, strategy):
        """A truly unchanged plan must not re-inject (keeps the context lean)."""
        rs = strategy.init_run_state()
        rs.plan = [
            DAGNode(id="a", description="first", depends_on=[]),
            DAGNode(id="b", description="second", depends_on=["a"]),
        ]
        strategy._inject_plan_status()
        strategy._inject_plan_status()
        assert len(strategy.ctx.message.end_messages) == 1

    def test_record_signature_and_stall(self, strategy):
        asyncio_run(strategy.intro_step("execute"))
        from amrita_core.types import ToolCall

        for _ in range(3):
            strategy._record_tool_signature(
                ToolCall(
                    id="t1",
                    function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
                )
            )
        assert strategy._detect_step_stall() is True

    def test_give_up_prompt_injected_once(self, strategy):
        asyncio_run(strategy.intro_step("execute"))
        from amrita_core.types import ToolCall

        for _ in range(3):
            strategy._record_tool_signature(
                ToolCall(
                    id="t1",
                    function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
                )
            )
        assert strategy._detect_step_stall() is True
        asyncio_run(strategy._inject_give_up_prompt())
        asyncio_run(strategy._inject_give_up_prompt())  # second call must be a no-op
        rs = strategy.run_state
        assert rs.stall_injected is True
        # Exactly one user message appended with the give-up text.
        user_msgs = [
            m
            for m in strategy.ctx.message.unwrap(exclude_system=True)
            if getattr(m, "role", None) == "user"
            and "Give up when there are no solutions." in getattr(m, "content", "")
        ]
        assert len(user_msgs) == 1

    def test_summarize_step_degradation(self, strategy):
        """_summarize_step falls back gracefully when the LLM output is bad."""
        import asyncio
        from unittest.mock import patch

        asyncio_run(strategy.intro_step("execute"))

        async def fake_bad_generator():
            from amrita_core.types import UniResponse

            yield UniResponse(content="not json at all", tool_calls=None, usage=None)

        with patch(
            "amrita_core.components.step_nodes.call_completion",
            return_value=fake_bad_generator(),
        ):
            asyncio.run(strategy._summarize_step())
        rs = strategy.run_state
        assert rs.last_summary is not None
        assert rs.last_summary.verb == "Completed"  # degradation fallback
        assert rs.last_summary.object == "execute"

    def test_update_step_replan(self, strategy):
        asyncio_run(strategy.intro_step("analyze"))
        rs = strategy.run_state
        rs.plan = [DAGNode(id="a", description="old")]
        asyncio_run(
            strategy._handle_update_step(
                {"action": "replan", "dag": [{"id": "x", "description": "new"}]}
            )
        )
        assert [n.id for n in rs.plan] == ["x"]
        assert rs.plan_revision == 1

    def test_update_step_mark_done_and_remove(self, strategy):
        asyncio_run(strategy.intro_step("analyze"))
        rs = strategy.run_state
        rs.plan = [
            DAGNode(id="a", description="first"),
            DAGNode(id="b", description="second"),
        ]
        rs.current_step_id = "a"
        asyncio_run(strategy._handle_update_step({"action": "mark_done"}))
        assert rs.completed_step_ids == ["a"]
        asyncio_run(
            strategy._handle_update_step({"action": "remove_step", "node_id": "b"})
        )
        assert [n.id for n in rs.plan] == ["a"]

    # Step metadata emission (phase 2: push meta messages to the stream)

    def _captured_metadata(self, strategy):
        """All (content, metadata) pairs pushed via io_stream.yield_response."""
        return [
            call.args[0].get_full_content()["metadata"]
            for call in strategy.ctx.chat_object.io_stream.yield_response.call_args_list
            if hasattr(call.args[0], "get_full_content")
        ]

    def test_intro_emits_step_metadata(self, strategy):
        asyncio_run(strategy.intro_step("analyze"))
        metas = self._captured_metadata(strategy)
        assert any(
            m.get("type") == "step"
            and m.get("extra_type") == "intro"
            and m.get("phase") == "execute"
            and m.get("step_index") == 1
            for m in metas
        )

    def test_intro_node_emits_step_metadata(self, strategy):
        """Plan mode intro emits metadata with the DAG node id as phase."""
        rs = strategy.init_run_state()
        rs.plan = [DAGNode(id="search-web", description="Search the web")]
        asyncio_run(strategy.intro_step("node"))
        metas = self._captured_metadata(strategy)
        assert any(
            m.get("type") == "step"
            and m.get("extra_type") == "intro"
            and m.get("phase") == "search-web"
            and m.get("current_step_id") == "search-web"
            for m in metas
        )

    def test_simple_mode_skips_plan_verify_metadata(self, strategy):
        asyncio_run(strategy.intro_step("analyze"))  # triggers decomposition
        rs = strategy.run_state
        rs.simple_mode = True
        asyncio_run(strategy.intro_step("plan"))
        asyncio_run(strategy.intro_step("verify"))
        metas = self._captured_metadata(strategy)
        # Simple-mode plan/verify intro events must NOT be emitted.
        assert not any(
            m.get("extra_type") == "intro" and m.get("phase") in ("plan", "verify")
            for m in metas
        )

    def test_leave_execute_emits_summary_metadata(self, strategy):
        from unittest.mock import AsyncMock, patch

        asyncio_run(strategy.intro_step("execute"))
        rs = strategy.run_state
        rs.last_summary = StepSummary(verb="Reviewed", object="codebase")

        with patch.object(strategy, "_summarize_step", new=AsyncMock()):
            asyncio_run(strategy.leave_step("execute"))
        metas = self._captured_metadata(strategy)
        leave_metas = [
            m
            for m in metas
            if m.get("type") == "step" and m.get("extra_type") == "leave"
        ]
        assert leave_metas, "expected a step-leave metadata event"
        last = leave_metas[-1]
        assert last["phase"] == "execute"
        assert last["summary_verb"] == "Reviewed"
        assert last["summary_object"] == "codebase"

    def test_stall_emits_stall_metadata(self, strategy):
        asyncio_run(strategy.intro_step("execute"))
        rs = strategy.run_state
        for _ in range(3):
            rs.record_tool_call("search(123)")
        assert rs.is_stalled(2) is True
        asyncio_run(strategy._inject_give_up_prompt())
        metas = self._captured_metadata(strategy)
        assert any(
            m.get("type") == "step"
            and m.get("extra_type") == "stall"
            and m.get("injected") is True
            and m.get("signatures") == ["search(123)", "search(123)", "search(123)"]
            for m in metas
        )

    def test_after_iteration_injects_give_up_on_stall(self, strategy):
        """after_iteration (per-iteration hook) stops a stalled loop in place."""
        from amrita_core.types import ToolCall

        asyncio_run(strategy.intro_step("execute"))
        rs = strategy.run_state
        assert rs.stall_injected is False

        # One round below the trigger threshold (trigger=2) -> no injection.
        strategy._record_tool_signature(
            ToolCall(
                id="t0",
                function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
            )
        )
        asyncio_run(strategy.after_iteration())
        assert rs.stall_injected is False
        assert rs.exec_finished is False

        # Second identical signature crosses the trigger -> give-up injected and the loop termination flags are set.
        strategy._record_tool_signature(
            ToolCall(
                id="t1",
                function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
            )
        )
        asyncio_run(strategy.after_iteration())
        assert rs.stall_injected is True
        assert rs.exec_finished is True

        # Idempotent: further after_iteration calls must not re-inject.
        strategy._record_tool_signature(
            ToolCall(
                id="t2",
                function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
            )
        )
        asyncio_run(strategy.after_iteration())
        user_msgs = [
            m
            for m in strategy.ctx.message.unwrap(exclude_system=True)
            if getattr(m, "role", None) == "user"
            and "Give up when there are no solutions." in getattr(m, "content", "")
        ]
        assert len(user_msgs) == 1

    # Thinking-mode round-trip (DeepSeek requires reasoning_content back)

    def test_append_tool_result_carries_reasoning_content(self, strategy):
        """Assistant tool-call messages must carry the provider reasoning back.

        DeepSeek thinking mode rejects payloads whose assistant messages drop
        the ``reasoning_content`` (HTTP 400 "must be passed back to the API").
        """
        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(
            content=None,
            tool_calls=[tool_call],
            reasoning_content="thinking about the search",
        )
        asyncio_run(
            strategy._append_tool_results_batch(
                response_msg, [(tool_call, "result", None)]
            )
        )
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs, "expected an assistant tool-call message"
        assert assistant_msgs[-1].reasoning_content == "thinking about the search"

    def test_append_tool_result_without_reasoning(self, strategy):
        """No reasoning_content -> assistant message simply omits it."""
        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(content=None, tool_calls=[tool_call])
        asyncio_run(
            strategy._append_tool_results_batch(
                response_msg, [(tool_call, "result", None)]
            )
        )
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs[-1].reasoning_content is None

    def test_exec_one_error_append_carries_reasoning_content(self, strategy):
        """A raising tool must still round-trip ``reasoning_content``.

        Regression: the error branch (``_handle_error_append``) dropped the
        provider reasoning, unlike the success path — thinking-mode providers
        (DeepSeek even in OpenAI mode, Anthropic extended thinking) reject the
        next request with HTTP 400 "must be passed back". MCP-wrapped tools
        never hit this path (they return error strings, not exceptions), so
        only non-MCP/builtin tools were affected.
        """
        from unittest.mock import AsyncMock, patch

        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(
            content=None,
            tool_calls=[tool_call],
            reasoning_content="thinking about the search",
        )
        with patch.object(
            strategy,
            "call_tool",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            should_continue = asyncio_run(strategy._execute_tool_loop(response_msg))
        assert should_continue is True
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs, "expected an assistant tool-call message"
        assert assistant_msgs[-1].reasoning_content == "thinking about the search"
        tool_msgs = [m for m in msgs if getattr(m, "role", None) == "tool"]
        assert any(
            "ERR: Tool search execution failed" in getattr(m, "content", "")
            for m in tool_msgs
        )

    def test_exec_one_error_append_without_reasoning(self, strategy):
        """No reasoning_content -> error-path assistant message omits it."""
        from unittest.mock import AsyncMock, patch

        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(content=None, tool_calls=[tool_call])
        with patch.object(
            strategy,
            "call_tool",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            asyncio_run(strategy._execute_tool_loop(response_msg))
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs[-1].reasoning_content is None

    def test_append_tool_result_carries_reasoning_signature(self, strategy):
        """Anthropic extended thinking: the signature must round-trip too.

        Like ``reasoning_content``, the provider's ``reasoning_signature`` is
        carried back verbatim on the fabricated assistant message — Anthropic
        rejects requests whose assistant messages drop it.
        """
        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": '{"q": "x"}'},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(
            content=None,
            tool_calls=[tool_call],
            reasoning_content="thinking about the search",
            reasoning_signature="sig-abc123",
        )
        asyncio_run(
            strategy._append_tool_results_batch(
                response_msg, [(tool_call, "result", None)]
            )
        )
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs[-1].reasoning_content == "thinking about the search"
        assert assistant_msgs[-1].reasoning_signature == "sig-abc123"

    def test_append_tool_results_batch_keeps_concurrent_calls_together(self, strategy):
        """Concurrent calls stay in ONE assistant message followed by results.

        Splitting a concurrent batch into one assistant message per call (a)
        drops the model's reasoning from all but one of them and (b) makes the
        provider see an assistant ``tool_calls`` message without its matching
        tool results. Context coherence wins over message-count tidiness.
        """
        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        calls = [
            ToolCall(
                id=f"t{i}",
                function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
            )
            for i in (1, 2, 3)
        ]
        response_msg = UniResponse(
            content=None,
            tool_calls=calls,
            reasoning_content="I need all three at once",
        )
        asyncio_run(
            strategy._append_tool_results_batch(
                response_msg, [(tc, f"r{i}", None) for i, tc in enumerate(calls, 1)]
            )
        )
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant = [m for m in msgs if m.role == "assistant"]
        assert len(assistant) == 1, (
            f"expected one assistant message, got {len(assistant)}"
        )
        assert [tc.id for tc in assistant[0].tool_calls or []] == ["t1", "t2", "t3"]
        assert assistant[0].reasoning_content == "I need all three at once"
        # The three results follow immediately, in call order, with no gap.
        tail = msgs[msgs.index(assistant[0]) + 1 :][:3]
        assert [m.role for m in tail] == ["tool", "tool", "tool"]
        assert [m.tool_call_id for m in tail] == ["t1", "t2", "t3"]

    def test_exec_one_error_append_carries_reasoning_signature(self, strategy):
        """A raising tool must round-trip the signature and keep args verbatim.

        The error branch fabricates the assistant message exactly like the
        success path: original ``tool_call`` (arguments kept, not replaced
        with "{}") plus ``reasoning_content`` / ``reasoning_signature``. The
        failure is marked only by the ``ERR:``-prefixed ToolResult.
        """
        from unittest.mock import AsyncMock, patch

        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": '{"q": "x"}'},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(
            content=None,
            tool_calls=[tool_call],
            reasoning_content="thinking about the search",
            reasoning_signature="sig-abc123",
        )
        with patch.object(
            strategy,
            "call_tool",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            should_continue = asyncio_run(strategy._execute_tool_loop(response_msg))
        assert should_continue is True
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assistant_msgs = [m for m in msgs if m.role == "assistant"]
        assert assistant_msgs, "expected an assistant tool-call message"
        assert assistant_msgs[-1].reasoning_content == "thinking about the search"
        assert assistant_msgs[-1].reasoning_signature == "sig-abc123"
        # Original tool call kept verbatim (arguments round-trip, not "{}").
        assert assistant_msgs[-1].tool_calls[0].function.arguments == '{"q": "x"}'
        tool_msgs = [m for m in msgs if getattr(m, "role", None) == "tool"]
        assert any(
            "ERR: Tool search execution failed" in getattr(m, "content", "")
            for m in tool_msgs
        )

    def test_reasoning_error_appended_once(self, strategy):
        """A failed REASONING call appends exactly one assistant+tool pair.

        The error branch surfaces via ``_handle_error_append`` and then
        ``continue``s — the failed call never enters the collected batch,
        so the batch helper cannot append it a second time.
        """
        from unittest.mock import AsyncMock, patch

        from amrita_core.builtins.tools import REASONING_TOOL
        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        tool_call = ToolCall(
            id="r1",
            function={
                "name": REASONING_TOOL.function.name,
                "arguments": "{}",
            },  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(
            content=None,
            tool_calls=[tool_call],
            reasoning_content="thinking",
            reasoning_signature="sig-r1",
        )
        with patch.object(
            strategy,
            "_generate_reasoning_content",
            new=AsyncMock(side_effect=RuntimeError("boom")),
        ):
            should_continue = asyncio_run(strategy._execute_tool_loop(response_msg))
        assert should_continue is True
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        # Exactly one assistant message and one tool message — never twice.
        assistant_msgs = [m for m in msgs if m.role == "assistant" and m.tool_calls]
        tool_msgs = [m for m in msgs if getattr(m, "role", None) == "tool"]
        assert len(assistant_msgs) == 1
        assert len(tool_msgs) == 1
        # Verbatim reasoning fields on the fabricated assistant message.
        assert assistant_msgs[0].reasoning_content == "thinking"
        assert assistant_msgs[0].reasoning_signature == "sig-r1"
        # The failure is marked only by the ERR: ToolResult content.
        assert "ERR: Tool think_and_reason execution failed" in tool_msgs[0].content

    # Concurrent results must NOT be split: ONE assistant message with all tool_calls (verbatim fields), then ALL ToolResults in input order.

    def test_concurrent_tool_calls_not_split(self, strategy):
        """Concurrent tool calls stay together: one assistant message, all
        results appended after it — success and failure alike.

        The fabricated assistant message carries every tool_call plus the
        provider's fields verbatim (extra fields included), followed by one
        ToolResult per call; the failure is marked only by its ``ERR:``
        ToolResult content.
        """
        from unittest.mock import AsyncMock, patch

        from amrita_core.types import ToolCall, UniResponse

        asyncio_run(strategy.intro_step("execute"))
        calls = [
            ToolCall(
                id="t1",
                function={"name": "search", "arguments": '{"q": "a"}'},  # pyright: ignore[reportArgumentType]
            ),
            ToolCall(
                id="t2",
                function={"name": "wiki", "arguments": '{"q": "b"}'},  # pyright: ignore[reportArgumentType]
            ),
            ToolCall(
                id="t3",
                function={"name": "calc", "arguments": '{"expr": "1+1"}'},  # pyright: ignore[reportArgumentType]
            ),
        ]
        response_msg = UniResponse.model_validate(
            {
                "content": None,
                "tool_calls": calls,
                "reasoning_content": "thinking about the search",
                "reasoning_signature": "sig-abc123",
                "provider_extra": "keep-me",  # extra field must round-trip verbatim
            }
        )

        async def fake_call(tc):
            if tc.id == "t3":
                raise RuntimeError("boom")
            return f"result-{tc.id}"

        with patch.object(
            strategy,
            "call_tool",
            new=AsyncMock(side_effect=fake_call),
        ):
            should_continue = asyncio_run(strategy._execute_tool_loop(response_msg))
        assert should_continue is True
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        # Exactly ONE assistant tool-call message for all three calls.
        assistant_msgs = [m for m in msgs if m.role == "assistant" and m.tool_calls]
        assert len(assistant_msgs) == 1
        assert [tc.id for tc in assistant_msgs[0].tool_calls] == ["t1", "t2", "t3"]
        # Verbatim fields (reasoning + extra) carried on the assistant message.
        assert assistant_msgs[0].reasoning_content == "thinking about the search"
        assert assistant_msgs[0].reasoning_signature == "sig-abc123"
        assert assistant_msgs[0].provider_extra == "keep-me"
        # ALL ToolResults follow, in input order; ERR only in tool content.
        tool_msgs = [m for m in msgs if getattr(m, "role", None) == "tool"]
        assert [getattr(m, "tool_call_id", None) for m in tool_msgs] == [
            "t1",
            "t2",
            "t3",
        ]
        contents = [getattr(m, "content", "") for m in tool_msgs]
        assert contents[0] == "result-t1"
        assert contents[1] == "result-t2"
        assert any("ERR: Tool calc execution failed" in c for c in contents)

    # Pre-execution cancellation (tool returns "Cancelled: ..." on stall)

    def test_should_cancel_tool_call_on_repeating_window(self, strategy):
        from amrita_core.types import ToolCall

        asyncio_run(strategy.intro_step("execute"))

        def make_call(i):
            return ToolCall(
                id=f"t{i}",
                function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
            )

        # trigger=2 (fixture). First call: recorded, not cancelled.
        c1 = make_call(1)
        strategy._record_tool_signature(c1)
        assert strategy._should_cancel_tool_call(c1) is False
        # Second identical call: stall window formed -> cancel.
        c2 = make_call(2)
        strategy._record_tool_signature(c2)
        assert strategy._should_cancel_tool_call(c2) is True

    def test_should_cancel_after_stall_injected(self, strategy):
        from amrita_core.types import ToolCall

        asyncio_run(strategy.intro_step("execute"))
        rs = strategy.run_state
        rs.stall_injected = True
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        # Once stalled, every further call is cancelled.
        assert strategy._should_cancel_tool_call(tool_call) is True


# Step lifecycle events (mutable events + StepAbortError control flow)


class TestStepLifecycleEvents:
    @pytest.fixture
    def strategy(self):
        from unittest.mock import AsyncMock, MagicMock

        from amrita_core.builtins.agent.react_comm import ReActAgentStrategy
        from amrita_core.chatmanager import ChatObject

        config = AmritaConfig()
        config.function_config = FunctionConfig()
        config.llm = LLMConfig()
        config.builtin.loop_reasoning_trigger = 2

        chat_obj = MagicMock(spec=ChatObject)
        chat_obj.session_id = "test-session"
        chat_obj.preset = ModelPreset(
            model="test-model", name="default-preset", api_key="fake-key"
        )
        chat_obj.config = config
        chat_obj.io_stream = MagicMock()
        chat_obj.io_stream.yield_response = AsyncMock()
        chat_obj.io_stream.set_queue_done = AsyncMock()
        chat_obj.usage = None

        train_msg = Message(role="system", content="Test system message")
        user_msg = Message(role="user", content="test user input")
        original_context = SendMessageWrap(
            train=train_msg,
            memory=[user_msg],
            user_query=user_msg,
        )
        ctx = StrategyContext(
            user_input="test user input",
            original_context=original_context,
            chat_object=chat_obj,
        )
        st = ReActAgentStrategy(ctx)
        st.tools_manager = MagicMock()
        st.tools_manager.tools_meta = MagicMock(return_value={})
        return st

    def test_intro_event_phase_override(self, strategy):
        """A matcher can redirect the Step phase via the mutable event."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepIntroEvent

        rs = strategy.init_run_state()

        matcher = Matcher("agent.step_intro", priority=1)

        async def override_phase(ev: StepIntroEvent):
            ev.override_phase = "custom-phase"

        matcher.handle()(override_phase)
        try:
            asyncio_run(strategy.intro_step("execute"))
            assert rs.current_phase == "custom-phase"
        finally:
            matcher._dead_at = datetime_now()

    def test_leave_event_summary_override(self, strategy):
        """A matcher can override the subject-predicate summary."""
        from unittest.mock import AsyncMock, patch

        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepLeaveEvent

        rs = strategy.init_run_state()

        matcher = Matcher("agent.step_leave", priority=1)

        async def override_summary(ev: StepLeaveEvent):
            ev.override_verb = "Reviewed"
            ev.override_object = "codebase"

        matcher.handle()(override_summary)
        try:
            asyncio_run(strategy.intro_step("execute"))
            with patch.object(strategy, "_summarize_step", new=AsyncMock()):
                asyncio_run(strategy.leave_step("execute"))
            assert rs.last_summary is not None
            assert rs.last_summary.verb == "Reviewed"
            assert rs.last_summary.object == "codebase"
        finally:
            matcher._dead_at = datetime_now()

    def test_iteration_event_abort_ends_step(self, strategy):
        """StepAbortError from a matcher ends the Step (exec_finished)."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import (
            StepAbortError,
            StepIterationEvent,
        )

        rs = strategy.init_run_state()

        matcher = Matcher("agent.step_iteration", priority=1)

        async def abort(ev: StepIterationEvent):
            raise StepAbortError("stop now")

        matcher.handle()(abort)
        try:
            asyncio_run(strategy.intro_step("execute"))
            assert rs.exec_finished is False
            asyncio_run(strategy.after_iteration())
            assert rs.exec_finished is True
        finally:
            matcher._dead_at = datetime_now()

    def test_iteration_event_end_step_flag(self, strategy):
        """A matcher can end the Step by setting end_step=True."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepIterationEvent

        rs = strategy.init_run_state()

        matcher = Matcher("agent.step_iteration", priority=1)

        async def end_step(ev: StepIterationEvent):
            ev.end_step = True

        matcher.handle()(end_step)
        try:
            asyncio_run(strategy.intro_step("execute"))
            asyncio_run(strategy.after_iteration())
            assert rs.exec_finished is True
        finally:
            matcher._dead_at = datetime_now()

    # Tool-call events (pre-call rewrite/cancel, post-call rewrite/skip)

    def test_tool_call_event_cancel(self, strategy):
        """A matcher can cancel a regular tool call before execution."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolCallEvent
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_call", priority=1)

        async def cancel_call(ev: StepToolCallEvent):
            ev.cancel = True

        matcher.handle()(cancel_call)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            args, cancel = asyncio_run(strategy._trigger_tool_call_event(tool_call))
            assert cancel is True
            assert args == "{}"
        finally:
            matcher._dead_at = datetime_now()

    def test_tool_call_event_abort(self, strategy):
        """StepAbortError from a pre-call matcher cancels the call."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import (
            StepAbortError,
            StepToolCallEvent,
        )
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_call", priority=1)

        async def abort(ev: StepToolCallEvent):
            raise StepAbortError("stop tool")

        matcher.handle()(abort)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            args, cancel = asyncio_run(strategy._trigger_tool_call_event(tool_call))
            assert cancel is True
            assert args == "{}"
        finally:
            matcher._dead_at = datetime_now()

    def test_tool_call_event_rewrites_arguments(self, strategy):
        """A matcher can rewrite tool arguments before execution."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolCallEvent
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_call", priority=1)

        async def rewrite(ev: StepToolCallEvent):
            ev.arguments = '{"q": "patched"}'

        matcher.handle()(rewrite)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            args, cancel = asyncio_run(strategy._trigger_tool_call_event(tool_call))
            assert cancel is False
            assert args == '{"q": "patched"}'
        finally:
            matcher._dead_at = datetime_now()

    def test_tool_return_event_rewrites_result(self, strategy):
        """A matcher can rewrite the tool result before append."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolReturnEvent
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_return", priority=1)

        async def rewrite(ev: StepToolReturnEvent):
            ev.result = "patched result"

        matcher.handle()(rewrite)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            result, skip_append = asyncio_run(
                strategy._trigger_tool_return_event(tool_call, "raw result")
            )
            assert skip_append is False
            assert result == "patched result"
        finally:
            matcher._dead_at = datetime_now()

    def test_tool_return_event_skip_append(self, strategy):
        """A matcher can skip writing the result back to context."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolReturnEvent
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_return", priority=1)

        async def skip(ev: StepToolReturnEvent):
            ev.skip_append = True

        matcher.handle()(skip)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            result, skip_append = asyncio_run(
                strategy._trigger_tool_return_event(tool_call, "raw result")
            )
            assert skip_append is True
            assert result == "raw result"
        finally:
            matcher._dead_at = datetime_now()

    def test_tool_return_event_abort(self, strategy):
        """StepAbortError from a post-call matcher skips the append."""
        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import (
            StepAbortError,
            StepToolReturnEvent,
        )
        from amrita_core.types import ToolCall

        matcher = Matcher("agent.tool_return", priority=1)

        async def abort(ev: StepToolReturnEvent):
            raise StepAbortError("skip result")

        matcher.handle()(abort)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        try:
            result, skip_append = asyncio_run(
                strategy._trigger_tool_return_event(tool_call, "raw result")
            )
            assert skip_append is True
            assert result == "raw result"
        finally:
            matcher._dead_at = datetime_now()

    def test_exec_one_cancel_short_circuits_call(self, strategy):
        """Cancelled tool calls never reach call_tool."""
        from unittest.mock import AsyncMock, patch

        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolCallEvent
        from amrita_core.types import ToolCall, UniResponse

        matcher = Matcher("agent.tool_call", priority=1)

        async def cancel_call(ev: StepToolCallEvent):
            ev.cancel = True

        matcher.handle()(cancel_call)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(content=None, tool_calls=[tool_call])
        try:
            with patch.object(strategy, "call_tool", new=AsyncMock()) as call_tool:
                should_continue = asyncio_run(strategy._execute_tool_loop(response_msg))
            assert should_continue is True
            call_tool.assert_not_awaited()
        finally:
            matcher._dead_at = datetime_now()

    def test_exec_one_skips_append_on_skip_flag(self, strategy):
        """skip_append=True -> nothing is written back to the context."""
        from unittest.mock import AsyncMock, patch

        from amrita_sense.hook.matcher import Matcher

        from amrita_core.builtins.agent.events import StepToolReturnEvent
        from amrita_core.types import ToolCall, UniResponse

        matcher = Matcher("agent.tool_return", priority=1)

        async def skip(ev: StepToolReturnEvent):
            ev.skip_append = True

        matcher.handle()(skip)
        tool_call = ToolCall(
            id="t1",
            function={"name": "search", "arguments": "{}"},  # pyright: ignore[reportArgumentType]
        )
        response_msg = UniResponse(content=None, tool_calls=[tool_call])
        try:
            with patch.object(
                strategy, "call_tool", new=AsyncMock(return_value="raw result")
            ):
                asyncio_run(strategy._execute_tool_loop(response_msg))
            tool_msgs = [
                m
                for m in strategy.ctx.message.unwrap(exclude_system=True)
                if getattr(m, "role", None) == "tool"
            ]
            assert not any(
                getattr(m, "content", None) == "raw result" for m in tool_msgs
            )
        finally:
            matcher._dead_at = datetime_now()


# Offered and legacy reverse-stream items drain into context as plain user messages.


class TestInboxDrain:
    """Inbox messages land in the context without any prefix."""

    @pytest.fixture
    def strategy(self):
        from unittest.mock import MagicMock

        from amrita_sense.streaming import SuspendObjectStream

        from amrita_core.builtins.agent.react_comm import ReActAgentStrategy
        from amrita_core.chatmanager import ChatObject
        from amrita_core.contexts import InteractionState
        from amrita_core.enums import SuspendEnum
        from amrita_core.interaction import InteractionInbox, InteractionSpec

        config = AmritaConfig()
        config.function_config = FunctionConfig()
        config.llm = LLMConfig()
        config.builtin.loop_reasoning_trigger = 2

        chat_obj = MagicMock(spec=ChatObject)
        chat_obj.session_id = "test-session"
        chat_obj.preset = ModelPreset(
            model="test-model", name="default-preset", api_key="fake-key"
        )
        chat_obj.config = config
        # Real bidirectional stream: yield_response buffers internally (no consumer attached) and the reverse channel stays usable.
        chat_obj.io_stream = SuspendObjectStream()
        chat_obj.usage = None
        inbox = InteractionInbox(
            chat_obj.io_stream,
            session_id="test-session",
            spec=InteractionSpec(points=(SuspendEnum.STEP_BOUNDARY.value,)),
        )
        chat_obj._di_interaction = InteractionState(inbox=inbox)

        train_msg = Message(role="system", content="Test system message")
        user_msg = Message(role="user", content="test user input")
        original_context = SendMessageWrap(
            train=train_msg,
            memory=[user_msg],
            user_query=user_msg,
        )
        ctx = StrategyContext(
            user_input="test user input",
            original_context=original_context,
            chat_object=chat_obj,
            io_stream=chat_obj.io_stream,
        )
        st = ReActAgentStrategy(ctx)
        st.tools_manager = MagicMock()
        st.tools_manager.tools_meta = MagicMock(return_value={})
        return st

    def test_offered_message_is_inserted_without_marker(self, strategy):
        """An offered message becomes a plain user message with metadata."""
        result = asyncio_run(strategy.inbox.offer("human says hi"))
        assert result.accepted is True

        asyncio_run(strategy.drain_inbox())

        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assert msgs[-1].role == "user"
        assert msgs[-1].content == "human says hi"
        assert msgs[-1].interaction_metadata is not None
        assert msgs[-1].interaction_metadata["source"] == "user"
        assert "[peer message]" not in msgs[-1].content

    def test_no_message_is_noop(self, strategy):
        asyncio_run(strategy.drain_inbox())
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assert len(msgs) == 2  # memory entry + user_query, both the original input
        assert all(m.content == "test user input" for m in msgs)

    def test_offer_after_finish_is_rejected(self, strategy):
        """Once the turn finishes, offers are not deliverable and drain is a no-op."""
        strategy.inbox.finish()
        result = asyncio_run(strategy.inbox.offer("too late"))
        assert result.accepted is False
        assert result.reason == "no_active_run"

        asyncio_run(strategy.drain_inbox())
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assert all(m.content != "too late" for m in msgs)

    def test_legacy_reverse_stream_is_forwarded(self, strategy):
        """send_to_producer keeps working: items are appended in order, unmarked."""
        stream = strategy.io_stream
        asyncio_run(stream.send_to_producer("human says hi"))
        asyncio_run(stream.send_to_producer({"key": "value"}))

        asyncio_run(strategy.drain_inbox())

        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        user_msgs = msgs[2:]
        assert [m.content for m in user_msgs] == ["human says hi", "{'key': 'value'}"]
        assert all(m.interaction_metadata is not None for m in user_msgs)
        assert all(
            "[peer message]" not in m.content
            for m in user_msgs
            if isinstance(m.content, str)
        )

    def test_deprecated_alias_still_drains(self, strategy):
        asyncio_run(strategy.inbox.offer("via alias"))
        asyncio_run(strategy.drain_peer_input())
        msgs = strategy.ctx.message.unwrap(exclude_system=True)
        assert msgs[-1].content == "via alias"


def datetime_now():
    from datetime import datetime, timedelta

    return datetime.now() - timedelta(seconds=1)


def asyncio_run(coro):
    import asyncio

    return asyncio.run(coro)


# Token budget (real per-run budget injected from config)


class TestTokenBudget:
    def test_exhausted_without_budget(self):
        """Budget disabled (-1, the default) -> never exhausted."""
        budget = TokenBudget()
        assert budget.budget == -1  # disabled by default
        budget.update(
            type(
                "U",
                (),
                {"prompt_tokens": 10**9, "completion_tokens": 0, "total_tokens": 0},
            )()  # pyright: ignore[reportArgumentType]
        )
        assert budget.exhausted is False

    def test_exhausted_disabled_explicitly(self):
        """An explicit -1 budget keeps exhausted False forever."""
        budget = TokenBudget(budget=-1)
        budget.update(
            type(
                "U",
                (),
                {"prompt_tokens": 10**9, "completion_tokens": 0, "total_tokens": 0},
            )()  # pyright: ignore[reportArgumentType]
        )
        assert budget.exhausted is False
        budget.reset()
        assert budget.exhausted is False

    def test_exhausted_zero_budget_disabled(self):
        """A zero budget is treated as disabled (never exhausted)."""
        budget = TokenBudget(budget=0)
        budget.update(
            type(
                "U",
                (),
                {"prompt_tokens": 10**9, "completion_tokens": 0, "total_tokens": 0},
            )()  # pyright: ignore[reportArgumentType]
        )
        assert budget.exhausted is False

    def test_exhausted_reaches_budget(self):
        budget = TokenBudget(budget=100)
        budget.update(
            type(
                "U",
                (),
                {"prompt_tokens": 50, "completion_tokens": 0, "total_tokens": 0},
            )()  # pyright: ignore[reportArgumentType]
        )
        assert budget.exhausted is False
        budget.update(
            type(
                "U",
                (),
                {"prompt_tokens": 50, "completion_tokens": 0, "total_tokens": 0},
            )()  # pyright: ignore[reportArgumentType]
        )
        assert budget.exhausted is True

    def test_budget_injected_from_config(self, strategy):
        """init_run_state injects config.function_config.agent_step_token_budget."""
        strategy.config.function_config.agent_step_token_budget = 200
        rs = strategy.init_run_state()
        assert rs.tokens.budget == 200
        assert rs.tokens.exhausted is False

    def test_window_takes_the_latest_request_not_the_sum(self, strategy):
        """Several requests in one Step must not add up into the budget.

        Every request reports the whole context it carried, so a Step that
        made two 120-token calls against a 200-token budget used to read 240
        and stop the loop a step early.
        """
        from amrita_core.types import UniResponseUsage
        from amrita_core.usage import SessionUsageProxy

        strategy.config.function_config.agent_step_token_budget = 200
        rs = strategy.init_run_state()
        proxy = SessionUsageProxy("budget-test", "budget-stream")
        rs.step_started_ts = 1000.0
        for _ in range(2):
            proxy.record(
                UniResponseUsage(
                    prompt_tokens=120, completion_tokens=0, total_tokens=120
                )
            )
        rs.tokens.refresh_window(proxy, rs.step_started_ts)
        assert rs.tokens.prompt_tokens == 120
        assert rs.tokens.exhausted is False


# Between-Step history compression (real implementation)


class TestBetweenStepCompression:
    @pytest.fixture
    def strategy_with_history(self, strategy):
        """Strategy whose context has a few folded history messages."""
        from amrita_core.types import ToolCall, ToolResult

        wrap = strategy.ctx.message
        # Old history that will be folded: user -> assistant(tool_calls) -> tool.
        wrap.memory = [
            Message(role="user", content="old turn 1"),
            Message(
                role="assistant",
                content=None,
                tool_calls=[
                    ToolCall(
                        id="t1",
                        function=Function(
                            name="search",
                            arguments='{"q": "old"}',
                        ),
                    )
                ],
            ),
            ToolResult(
                role="tool", name="search", content="old result", tool_call_id="t1"
            ),
            Message(role="user", content="old turn 2"),
        ]
        # Threshold = preset.max_context * compaction_trigger_ratio = 100.
        strategy.preset.max_context = 100
        strategy.config.llm.compaction_trigger_ratio = 1.0
        return strategy

    @staticmethod
    def _bind_ledger(strategy, stream_id="compress-test"):
        """Bind a real run ledger and return its proxy for the strategy."""
        from amrita_core.usage import SessionUsageProxy

        strategy.ctx.usage = SessionUsageProxy("compress-test", stream_id)
        return strategy.ctx.usage

    def test_window_reads_the_latest_request(self, strategy_with_history):
        """A Step's several requests each carry the whole context.

        Summing them counts the same history once per call, which tripped the
        between-Step threshold at a fraction of the real window.
        """
        from amrita_core.types import UniResponseUsage

        st = strategy_with_history
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        for prompt in (150, 160, 170):
            proxy.record(
                UniResponseUsage(
                    prompt_tokens=prompt, completion_tokens=0, total_tokens=prompt
                )
            )
        rs.tokens.refresh_window(proxy, rs.step_started_ts)
        assert rs.tokens.prompt_tokens == 170

    def test_noop_below_threshold(self, strategy_with_history):
        """Below the threshold -> no LLM call, history untouched."""
        from unittest.mock import patch

        from amrita_core.types import UniResponseUsage

        st = strategy_with_history
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(prompt_tokens=50, completion_tokens=0, total_tokens=50)
        )

        with patch(
            "amrita_core.components.compaction.call_completion",
            side_effect=AssertionError("LLM must not be called below threshold"),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert len(st.ctx.message.memory) == 4  # untouched

    def test_noop_when_history_management_is_disabled(self, strategy_with_history):
        """context_strategy="none" -> history is never touched."""
        from unittest.mock import patch

        from amrita_core.types import UniResponseUsage

        st = strategy_with_history
        st.config.llm.context_strategy = "none"
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(
                prompt_tokens=10**6, completion_tokens=0, total_tokens=10**6
            )
        )

        with patch(
            "amrita_core.components.compaction.call_completion",
            side_effect=AssertionError(
                "LLM must not be called with history management disabled"
            ),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert len(st.ctx.message.memory) == 4  # untouched

    def test_slide_drops_between_steps_without_calling_the_model(
        self, strategy_with_history
    ):
        """context_strategy="slide" -> drop messages, never summarize."""
        from unittest.mock import patch

        from amrita_core.types import UniResponseUsage

        st = strategy_with_history
        st.config.llm.context_strategy = "slide"
        st.config.llm.compaction_trigger_ratio = 1.0
        st.config.llm.slide_target_ratio = 0.5
        st.config.llm.session_tokens_windows = 1000
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(prompt_tokens=1000, completion_tokens=0, total_tokens=1000)
        )

        with patch(
            "amrita_core.components.compaction.call_completion",
            side_effect=AssertionError("slide must not call the model"),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert len(st.ctx.message.memory) < 4
        assert st.ctx.message.memory[0].role == "user"

    def test_noop_when_window_very_large(self, strategy_with_history):
        """A window far above the prompt size behaves like disabled."""
        from unittest.mock import patch

        from amrita_core.types import UniResponseUsage

        st = strategy_with_history
        st.preset.max_context = 10**9
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(
                prompt_tokens=10**6, completion_tokens=0, total_tokens=10**6
            )
        )

        with patch(
            "amrita_core.components.compaction.call_completion",
            side_effect=AssertionError("LLM must not be called below the threshold"),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert len(st.ctx.message.memory) == 4

    def test_compresses_history_and_resets_baseline(self, strategy_with_history):
        """Above threshold -> LLM summary replaces the folded prefix.

        The prompt window is driven by the ledger proxy: the Step's usage is
        recorded via the proxy and ``refresh_window`` picks it up before the
        threshold check.
        """
        from unittest.mock import patch

        from amrita_core.types import UniResponse, UniResponseUsage

        st = strategy_with_history
        rs = st.init_run_state()
        proxy = self._bind_ledger(st)
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(prompt_tokens=150, completion_tokens=0, total_tokens=150)
        )

        async def fake_generator():
            yield UniResponse(
                content="summarized old turns",
                tool_calls=None,
                usage=UniResponseUsage(
                    prompt_tokens=10, completion_tokens=5, total_tokens=15
                ),
            )

        with patch(
            "amrita_core.components.compaction.call_completion",
            return_value=fake_generator(),
        ):
            asyncio_run(st._compress_history_between_steps())
        memory = st.ctx.message.memory
        # user + assistant(tool_calls) + ToolResult folded -> summary + tail.
        assert len(memory) == 2
        assert "[Summary of previous steps]" in memory[0].content
        assert memory[1].content == "old turn 2"
        # The summary LLM call usage is recorded by libchat's gateway layer; the baseline prompt window is reset after compression.
        assert rs.tokens.prompt_tokens == 0

    def test_budget_survives_baseline_reset(self, strategy_with_history):
        """reset() keeps the configured budget — exhausted stays live."""
        from unittest.mock import patch

        from amrita_core.types import UniResponse, UniResponseUsage

        st = strategy_with_history
        st.config.function_config.agent_step_token_budget = 200
        rs = st.init_run_state()
        proxy = self._bind_ledger(st, "compress-budget")
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(prompt_tokens=150, completion_tokens=0, total_tokens=150)
        )

        async def fake_generator():
            yield UniResponse(
                content="summarized",
                tool_calls=None,
                usage=None,
            )

        with patch(
            "amrita_core.components.compaction.call_completion",
            return_value=fake_generator(),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert rs.tokens.prompt_tokens == 0
        assert rs.tokens.budget == 200  # budget survives the reset
        # The next Step can still hit the budget.
        rs.tokens.prompt_tokens = 200
        assert rs.tokens.exhausted is True

    def test_fold_keeps_tool_pairing_intact(self, strategy_with_history):
        """The kept tail must stay well-formed: no dangling tool message."""
        from unittest.mock import patch

        from amrita_core.types import (
            ToolCall,
            ToolResult,
            UniResponse,
            UniResponseUsage,
        )

        st = strategy_with_history
        wrap = st.ctx.message
        # Tail starts at a user message so the assistant(tool_calls) below keeps its ToolResult; the older turn is what gets folded.
        wrap.memory = [
            Message(role="user", content="old turn"),
            Message(role="assistant", content="old answer"),
            Message(role="user", content="current turn"),
            Message(
                role="assistant",
                content=None,
                tool_calls=[
                    ToolCall(
                        id="t2",
                        function=Function(name="read", arguments="{}"),
                    )
                ],
            ),
            ToolResult(
                role="tool", name="read", content="kept result", tool_call_id="t2"
            ),
        ]
        rs = st.init_run_state()
        proxy = self._bind_ledger(st, "compress-pair")
        rs.step_started_ts = 1000.0
        proxy.record(
            UniResponseUsage(prompt_tokens=200, completion_tokens=0, total_tokens=200)
        )

        async def fake_generator():
            yield UniResponse(
                content="folded the old turn",
                tool_calls=None,
                usage=None,
            )

        with patch(
            "amrita_core.components.compaction.call_completion",
            return_value=fake_generator(),
        ):
            asyncio_run(st._compress_history_between_steps())
        memory = st.ctx.message.memory
        # Summary + current turn + assistant(tool_calls) + ToolResult.
        assert len(memory) == 4
        assert memory[0].role == "user"
        assert memory[1].content == "current turn"
        assert memory[2].tool_calls is not None
        assert memory[3].role == "tool"

    def test_empty_summary_keeps_history(self, strategy_with_history):
        """LLM returns empty -> history untouched, baseline reset (no retry loop)."""
        from unittest.mock import patch

        from amrita_core.types import UniResponse

        st = strategy_with_history
        rs = st.init_run_state()
        rs.tokens.prompt_tokens = 150

        async def fake_generator():
            yield UniResponse(content="", tool_calls=None, usage=None)

        with patch(
            "amrita_core.components.compaction.call_completion",
            return_value=fake_generator(),
        ):
            asyncio_run(st._compress_history_between_steps())
        assert len(st.ctx.message.memory) == 4  # kept
        assert rs.tokens.prompt_tokens == 0  # baseline reset


class TestStepNodes:
    """The Step boundary as graph control flow (components/step_nodes.py).

    The strategy wrappers are covered above; these tests drive the predicates
    and the STEP_BODY branches directly, so the workflow path is exercised
    rather than only ``intro_step``.
    """

    def test_predicates_cover_the_four_step_kinds(self):
        from amrita_core.components import step_nodes as sn

        rs = AgentRunState()
        # First Step: decompose has not decided yet.
        assert sn.needs_decomposition(rs) is True
        assert sn.has_ready_node(rs) is False
        assert sn.plan_exhausted(rs) is False
        assert sn.should_inject_plan_status(rs) is False

        # After a simple decision: bare run.
        rs.decomposition_done = True
        rs.simple_mode = True
        assert sn.needs_decomposition(rs) is False
        assert sn.uses_simple_step(rs) is True

        # Plan mode with a ready node.
        rs.simple_mode = False
        rs.plan = [DAGNode(id="a", description="first")]
        assert sn.uses_simple_step(rs) is False
        assert sn.has_ready_node(rs) is True
        assert sn.plan_exhausted(rs) is False
        assert sn.should_inject_plan_status(rs) is True

        # Every node done: the plan is exhausted.
        rs.completed_step_ids = ["a"]
        assert sn.has_ready_node(rs) is False
        assert sn.plan_exhausted(rs) is True

    def test_plan_update_table_reports_unknown_actions(self, strategy):
        from amrita_core.components import step_nodes as sn

        rs = strategy.init_run_state()
        before = rs.plan_revision
        sn.apply_plan_update(strategy, {"action": "no-such-action"})
        assert rs.plan_revision == before + 1
        assert rs.plan is None

    def test_step_body_runs_the_graph_branches(self, strategy):
        """The rendered workflow opens exactly one Step and consumes the mark."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from amrita_sense import WorkflowInterpreter

        from amrita_core.contexts import (
            AbilityState,
            AgentLoopState,
            MemoryContext,
            RespState,
            SessionMetadata,
            StrategyPayload,
            WorkingState,
        )

        ctx = strategy.ctx
        io = strategy.io_stream
        io._wait_for_continue = AsyncMock()
        rs = strategy.init_run_state()
        loop = AgentLoopState(strategy=strategy, run_state=rs, stg_ctx=ctx)
        loop.ctx_backup = ctx.original_context
        wok = WorkingState(context_wrap=ctx.original_context)
        ab = AbilityState(
            config=strategy.config,
            slot=MagicMock(),
            ability=None,
            preset=strategy.preset,
        )

        async def _run() -> None:
            interp = WorkflowInterpreter(
                STEP_BODY.render(),
                io,
                extra_args=(
                    ctx.chat_object,
                    ab,
                    MemoryContext(),
                    wok,
                    RespState(),
                    None,
                    loop,
                    StrategyPayload(strategy),
                    None,
                    SessionMetadata(),
                ),
            )
            await interp.run()

        def _offline(*args, **kwargs):
            raise RuntimeError("offline")

        # Offline: the decompose call fails and degrades to simple mode.
        with patch(
            "amrita_core.components.step_nodes.call_completion",
            new=_offline,
        ):
            asyncio_run(_run())

        assert rs.decomposition_done is True
        assert rs.simple_mode is True
        assert rs.step_index == 1
        assert rs.current_phase == "execute"
        # The graph branch opened the Step; intro_step consumed the mark.
        assert rs.open_step_index == -1


class TestRemovedStepCompletion:
    """``complete_current_node`` must not resurrect a node the plan dropped."""

    def test_complete_skips_a_node_removed_from_the_plan(self):
        rs = AgentRunState()
        rs.plan = [
            DAGNode(id="a", description="first"),
            DAGNode(id="b", description="second"),
        ]
        rs.begin_node(rs.plan[1])
        # update_step(remove_step) while "b" is the current Step.
        rs.plan = [node for node in rs.plan if node.id != "b"]
        rs.complete_current_node()
        assert rs.completed_step_ids == []
        assert rs.current_step_id is None

    def test_normal_completion_still_records_the_node(self):
        rs = AgentRunState()
        rs.plan = [DAGNode(id="a", description="first")]
        rs.begin_node(rs.plan[0])
        rs.complete_current_node()
        assert rs.completed_step_ids == ["a"]

    def test_remove_step_then_leave_keeps_the_progress_set_consistent(self, strategy):
        rs = strategy.init_run_state()
        rs.plan = [
            DAGNode(id="a", description="first"),
            DAGNode(id="b", description="second"),
        ]
        rs.begin_node(rs.plan[1])
        asyncio_run(
            strategy._handle_update_step({"action": "remove_step", "node_id": "b"})
        )
        # leave_step calls this after the Step ends.
        rs.complete_current_node()
        assert [node.id for node in rs.plan] == ["a"]
        assert rs.completed_step_ids == []
