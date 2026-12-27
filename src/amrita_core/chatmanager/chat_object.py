import asyncio
import copy
from asyncio import Task
from collections.abc import Awaitable, Callable
from datetime import datetime
from functools import wraps
from io import StringIO
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import uuid4

from amrita_sense import (
    WHILE,
    Node,
    NodeCompose,
    NodeComposeRendered,
    WorkflowInterpreter,
)
from amrita_sense.hook.matcher import MatcherFactory as MatcherManager
from amrita_sense.instructions.native import NATIVE_DO, NATIVE_IF
from amrita_sense.instructions.subprogram import SubprogramStorage
from amrita_sense.logging import logger
from amrita_sense.streaming import SuspendObjectStream
from jinja2 import Template
from pytz import utc
from typing_extensions import Self

from amrita_core._compat import exc_ignored_disabled
from amrita_core.agent.context import build_strategy_context
from amrita_core.agent.strategy import (
    AgentStrategy,
    StrategyLikedObject,
)
from amrita_core.base.backend import BackendSlots
from amrita_core.builtins.agent import ReActAgentStrategy
from amrita_core.builtins.backends import LegacyBackend
from amrita_core.components.compaction import MANAGE_CONTEXT, should_manage_context
from amrita_core.components.llm import JINJA2_RENDER, LLM_COMPLETION
from amrita_core.components.normalize import NORMALIZE_MESSAGES
from amrita_core.components.process import BUILD_MESSAGE, COMMIT_MEMORY, LOAD_STATE
from amrita_core.components.react import (
    AGENT_ENTRY,
    AGENT_POST_PROCESS,
    REACT_COUNTER,
    SINGLE_STRATEGY_CALL,
    STEP_BODY,
    task_cond,
)
from amrita_core.components.strategy import (
    RUN_INLINE_STRATEGY,
    is_agent_category,
    not_agent_category,
)
from amrita_core.config import AmritaConfig, get_config
from amrita_core.consts import DEFAULT_TEMPLATE
from amrita_core.contents import MessageContent, MessageWithMetadata
from amrita_core.contexts import (
    AbilityContext,
    AbilityState,
    AgentLoopState,
    DatabackendOptions,
    GeneralInput,
    InteractionState,
    MemoryContext,
    RespState,
    SessionMetadata,
    StrategyPayload,
    WorkingState,
)
from amrita_core.enums import (
    SuspendEnum,
)
from amrita_core.hook.event import CompletionEvent, PreCompletionEvent
from amrita_core.interaction import InteractionInbox, InteractionSpec
from amrita_core.libchat import RESPONSE_TYPE
from amrita_core.types import (
    USER_INPUT,
    Message,
    ModelPreset,
    SendMessageWrap,
    UniResponse,
    UniResponseUsage,
)

if TYPE_CHECKING:
    from amrita_core.builtins.agent.state import AgentRunState
from amrita_core.types.memory import MemoryModel
from amrita_core.usage import SessionUsageProxy
from amrita_core.utils import get_current_datetime_timestamp

from .base import BaseChatManager
from .chat_libs import chat_manager
from .chat_obj_meta import ChatObjectMeta

RESPONSE_CALLBACK_TYPE = Callable[[RESPONSE_TYPE], Awaitable[Any]] | None

# Type vars
FUNC_RET_T = TypeVar("FUNC_RET_T")


class ChatObject:
    """Chat processing object — control-flow orchestrator for a single session.

    **Responsibilities (keep these narrow to avoid a SuperClass):**

    * **DI composition** — creates and wires typed DI dataclasses
      (``AbilityState``, ``GeneralInput``, ``WorkingState``, ...) on ``__init__``.
    * **Workflow orchestration** — selects the pre-compiled workflow graph and
      runs it via ``WorkflowInterpreter``.
    * **Lifecycle management** — ``begin()`` / ``terminate()``, error capture,
      stream EOF signalling.

    **Anti-responsibilities (do NOT add methods for these):**

    * Strategy execution logic -> lives in ``agent/strategy.py`` and
      ``builtins/agent.py``; ChatObject only provides DI resources via
      ``StrategyContext`` fields.
    * Tool dispatch / LLM call protocol -> lives in ``libchat.py`` and adapters.
    * Message formatting / templates -> lives in Jinja2 templates and content
      types.

    **Extension rule:** when you need a new capability, add a typed DI
    dataclass in ``contexts.py`` and inject it via ``__init__`` extra_args —
    **don't** add a method or property on ChatObject.
    """

    # Identity
    _s_id: str  # Temporary session ID if assigned `session_id`

    # Timing
    end_at: datetime | None
    last_call: datetime  # Last internal function call time
    now_calling: str | None  # currently calling function name

    # IO-Stream
    io_stream: SuspendObjectStream[RESPONSE_TYPE]

    # Runtime State
    _is_running: bool  # Whether it is running
    _is_done: bool  # Whether it has completed
    _task: Task[None]  # (lateinit) set on runtime
    _err: BaseException | None  # Exception in runtime

    # Args for DI system
    _hook_args: tuple[Any, ...]
    _hook_kwargs: dict[str, Any]
    _raised_exc: tuple[type[BaseException], ...]

    # Workflow / Interpreter
    _workflow: NodeComposeRendered
    _interpreter: WorkflowInterpreter
    _middleware: (
        Callable[[Self], Awaitable[Any]] | None
    )  # Middleware for the whole workflow, will be set in __init__.

    # ChatObject temp storage
    _chatman: BaseChatManager

    # DI context references — component nodes read/write these via extra_args type injection
    _di_ability: AbilityState
    _di_memory: MemoryContext
    _di_working: WorkingState
    _di_resp: RespState
    _di_input: GeneralInput
    _di_loop: AgentLoopState
    _di_agent: StrategyPayload
    _di_opt: DatabackendOptions
    _di_session: SessionMetadata
    _di_interaction: InteractionState
    __slots__ = (
        "_chatman",
        "_di_ability",
        "_di_agent",
        "_di_input",
        "_di_interaction",
        "_di_loop",
        "_di_memory",
        "_di_opt",
        "_di_resp",
        "_di_session",
        "_di_working",
        "_err",
        "_hook_args",
        "_hook_kwargs",
        "_interpreter",
        "_is_done",
        "_is_running",
        "_middleware",
        "_raised_exc",
        "_s_id",
        "_task",
        "_workflow",
        "end_at",
        "io_stream",
        "last_call",
        "now_calling",
    )

    def __init__(
        self,
        train: dict[str, str] | Message[str],
        user_input: USER_INPUT,
        session_id: str | None = None,
        config: AmritaConfig | None = None,
        preset: ModelPreset | None = None,
        *,
        backend: BackendSlots | None = None,
        chat_man: BaseChatManager | None = None,
        train_template: Template = DEFAULT_TEMPLATE,
        io_stream: SuspendObjectStream[RESPONSE_TYPE] | None = None,
        jinja2_vars: dict[str, Any] | None = None,
        agent_strategy: type[AgentStrategy] | StrategyLikedObject = ReActAgentStrategy,
        hook_args: tuple[Any, ...] = (),
        hook_kwargs: dict[str, Any] | None = None,
        exception_ignored: tuple[type[BaseException], ...] = (),
        middleware: Callable[[Self], Awaitable[Any]] | None = None,
        archived_nodes: SubprogramStorage | None = None,
        backend_options: DatabackendOptions | None = None,
        workflow: NodeComposeRendered | None = None,
        interaction_spec: InteractionSpec | None = None,
    ) -> None:
        """Initialize a chat object

        Args:
            train: Training data (system prompts).
            user_input: Input from the user.
            session_id: Unique identifier for the session. When omitted, the
                object cannot persist or resume state across runs.
            config: Config used for this call. Defaults to global config.
            preset: Preset used for this call. Defaults to None (resolved at runtime).
            backend: Backend slots for memory and ability I/O. Defaults to
                LegacyBackend for both slots.
            chat_man: Manager that owns this chat object's lifecycle.
                Any :class:`BaseChatManager` subclass; defaults to the global
                :class:`ChatManager` instance.
            train_template: Jinja2 template used to format the system message.
            io_stream: External SuspendObjectStream instance.
                If None, a new one is created automatically.
            jinja2_vars: Variables to be passed to the template system.
            agent_strategy: Agent strategy to be used for execution.
                Accepts a strategy class or a pre-initialised StrategyLikedObject
                instance. Defaults to ReActAgentStrategy.
            hook_args: Positional arguments passed to event handlers.
            hook_kwargs: Keyword arguments passed to event handlers.
            exception_ignored: Exception types that should be re-raised
                if caught in event handlers.
            middleware: Async middleware for the whole workflow.
            archived_nodes: Additional node subprograms appended after the
                standard pipeline.
            backend_options: Fine-grained control over which backend
                fetch/commit operations are performed.
            workflow: Pre-rendered workflow to be executed.
            interaction_spec: Suspend points the workflow offers for a
                graceful stop. Defaults to the built-in step workflow's
                point; any other workflow is immediate-only unless it passes
                its own spec.
        """
        # Init runtime fields
        self._err = None
        self._is_done = False
        self._is_running = False
        self.now_calling = None
        self.end_at = None
        self._raised_exc = exception_ignored if not exc_ignored_disabled() else ()
        self.last_call = datetime.now(utc)

        # initialize iostream
        self.io_stream = io_stream or SuspendObjectStream()

        # Validate session_id
        if not session_id:
            raise ValueError("session_id must be provided")
        self._s_id = session_id
        if workflow and archived_nodes:
            raise ValueError("Cannot provide both workflow and archived_nodes")
        # Resolve locals (no longer stored directly on ChatObject)
        _stream_id = uuid4().hex
        _timestamp = get_current_datetime_timestamp()
        _time = datetime.now(utc)
        _config = config or get_config()
        _preset = preset
        _slot = backend if backend else BackendSlots(LegacyBackend(), LegacyBackend())
        _train = (
            train if isinstance(train, Message) else Message[str].model_validate(train)
        )
        _template = train_template
        _jv = jinja2_vars or {}
        if any(name in _jv for name in ("train", "self", "memory", "chatobj")):
            raise RuntimeError("Received a reserved keyword, please use another name.")
        _strategy = agent_strategy
        _bke_opt = backend_options or DatabackendOptions()

        # Identity check: a falsy manager (e.g. empty table) must not be replaced.
        self._chatman = chat_manager if chat_man is None else chat_man
        # Hook args
        hook_kwargs = hook_kwargs or {}
        self._hook_kwargs = hook_kwargs
        self._hook_args = hook_args
        self._middleware = middleware

        # DI context objects — passed via extra_args for type-based injection
        self._di_session = SessionMetadata(
            stream_id=_stream_id,
            session_id=self._s_id if hasattr(self, "_s_id") else "",
            timestamp=_timestamp,
            time=_time,
        )
        self._di_ability = AbilityState(
            preset=_preset,
            config=_config,
            slot=_slot,
        )
        self._di_input = GeneralInput(
            user_input=user_input,
            train=_train,
            template=_template,
            jinja2_vars=_jv,
        )
        self._di_memory = MemoryContext()
        self._di_working = WorkingState()
        self._di_resp = RespState(
            extra_usage=UniResponseUsage(
                prompt_tokens=0, completion_tokens=0, total_tokens=0
            )
        )
        self._di_loop = AgentLoopState()
        self._di_agent = StrategyPayload(strategy=_strategy)
        self._di_opt = _bke_opt

        # Workflow system
        wkfl = None
        if archived_nodes is not None:
            wkfl = NodeCompose(*_workflow) >> archived_nodes
        elif workflow is not None:
            wkfl = workflow
        self._workflow = (
            wkfl.render()
            if isinstance(wkfl, NodeCompose)
            else wkfl
            if wkfl is not None
            else _workflow_rendered
        )
        # Per-turn inbox; only the built-in step workflow declares a graceful suspend point.
        self._di_interaction = InteractionState(
            inbox=InteractionInbox(
                self.io_stream,
                session_id=self._s_id,
                spec=(
                    interaction_spec
                    if interaction_spec is not None
                    else (
                        InteractionSpec(
                            points=(SuspendEnum.STEP_BOUNDARY.value,),
                            boundary="after the current Step",
                        )
                        if self._workflow is step_workflow_rendered
                        else InteractionSpec()
                    )
                ),
                cancel_turn=self._cancel_active_turn,
                is_active=self._has_active_turn,
            )
        )
        self._interpreter = WorkflowInterpreter(
            self._workflow,
            self.io_stream,
            exception_ignored=exception_ignored,
            extra_args=(
                *hook_args,
                self,
                self._di_ability,
                self._di_memory,
                self._di_working,
                self._di_resp,
                self._di_input,
                self._di_loop,
                self._di_agent,
                self._di_opt,
                self._di_session,
            ),
            extra_kwargs=hook_kwargs,
        )

    #  Properties delegating to DI context

    @property
    def stream_id(self) -> str:
        return self._di_session.stream_id

    @stream_id.setter
    def stream_id(self, val: str) -> None:
        self._di_session.stream_id = val

    @property
    def timestamp(self) -> str:
        return self._di_session.timestamp

    @property
    def time(self) -> datetime:
        return self._di_session.time

    @property
    def config(self) -> AmritaConfig:
        return self._di_ability.config

    @config.setter
    def config(self, val: AmritaConfig) -> None:
        self._di_ability.config = val

    @property
    def preset(self) -> ModelPreset:
        p = self._di_ability.preset
        assert p is not None, "preset has not been loaded yet"
        return p

    @preset.setter
    def preset(self, val: ModelPreset) -> None:
        self._di_ability.preset = val

    @property
    def slot(self) -> BackendSlots:
        return self._di_ability.slot

    @property
    def strategy(self) -> type[AgentStrategy] | StrategyLikedObject:
        return self._di_agent.strategy

    @strategy.setter
    def strategy(self, val: type[AgentStrategy] | StrategyLikedObject) -> None:
        self._di_agent.strategy = val

    @property
    def user_input(self) -> USER_INPUT:
        return self._di_input.user_input

    @property
    def train(self) -> Message[str]:
        return self._di_input.train

    @train.setter
    def train(self, val: Message[str]) -> None:
        self._di_input.train = val

    @property
    def template(self) -> Template:
        return self._di_input.template

    @property
    def jinja2_vars(self) -> dict[str, Any]:
        return self._di_input.jinja2_vars

    @property
    def session_id(self) -> str:
        """
        Get the session ID for the workflow.
        Falls back to ``_s_id`` if DI session has not been initialized yet.
        """
        if hasattr(self, "_di_session"):
            return self._di_session.session_id
        return self._s_id

    @property
    def interaction(self) -> InteractionInbox:
        """Per-turn interaction inbox.

        Use ``await chat.interaction.offer(...)`` to park a mid-turn message,
        ``await chat.interaction.revoke(handle.id)`` to withdraw it, and
        ``await chat.interaction.request_stop("graceful" | "immediate")`` to
        end the turn.
        """
        return self._di_interaction.inbox

    @property
    def run_state(self) -> "AgentRunState | None":
        """Current step-level run state for the agent loop, if initialized."""
        return self._di_loop.run_state

    @property
    def usage(self) -> SessionUsageProxy | None:
        """Per-session usage accounting proxy, if attached."""
        return self._di_resp.usage

    @property
    def response(self) -> UniResponse | None:
        """Final or latest model response recorded for this turn."""
        return self._di_resp.response

    @response.setter
    def response(self, val: UniResponse | None) -> None:
        self._di_resp.response = val

    @property
    def ability(self) -> AbilityContext | None:
        """Runtime ability context (tools, presets, MCP clients) for this turn."""
        return self._di_ability.ability

    @property
    def data(self) -> MemoryModel:
        """
        Get the memory model for the workflow
        """
        if not hasattr(self, "_di_memory") or self._di_memory.memory is None:
            raise RuntimeError("Memory not initialized")
        return self._di_memory.memory

    @data.setter
    def data(self, val: MemoryModel):
        if not hasattr(self, "_di_memory"):
            object.__setattr__(self, "_di_memory", MemoryContext())
        self._di_memory.memory = val

    # Dunder / Magic methods

    def __await__(self):
        """
        Await for task completion
        """
        if not hasattr(self, "_task"):
            raise RuntimeError("ChatObject not running")
        return self._task.__await__()

    async def __aenter__(self) -> Self:
        if not hasattr(self, "_task"):
            raise RuntimeError("ChatObject not running")
        if self.io_stream._has_consumer:
            raise RuntimeError("ChatObject already has a consumer")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ):
        del exc_tb  # This is unused
        if exc_type is not None:
            self._err = exc_val
        self.terminate()
        await self

    # Monitoring

    @staticmethod
    def monitoring(func: Callable[..., Any]):
        """Decorator for monitoring.This decorator will ONLY BE USED in ChatObject."""

        @wraps(func)
        def inner(*args, **kwargs):
            self: ChatObject = args[0]  # This is Self
            self.last_call = datetime.now(utc)
            pev = self.now_calling
            self.now_calling = func.__name__
            try:
                return func(*args, **kwargs)
            finally:
                self.now_calling = pev

        return inner

    # Public API

    @monitoring
    def begin(self) -> Self:
        """Start chat object task"""
        if not hasattr(self, "_task"):
            logger.debug("Starting chat object task...")
            self._task = asyncio.create_task(self._entry())
        return self

    def _has_active_turn(self) -> bool:
        """Whether this object's turn task is still running."""
        task = getattr(self, "_task", None)
        return task is not None and not task.done()

    def _cancel_active_turn(self) -> bool:
        """Cancel the running turn; ``False`` when there is nothing to cancel."""
        if not self._has_active_turn():
            return False
        self.terminate()
        return True

    @monitoring
    def terminate(self) -> None:
        """
        Terminate task execution
        Sets the task status to completed and cancels the internal task
        """
        self._is_done = True
        self._is_running = False
        if hasattr(self, "_task") and not self._task.done():
            self._task.cancel()

    async def full_response(self) -> str:
        """Return the answer from the queue as a single string.

        Only answer chunks are collected. The same stream also carries
        structured :class:`MessageWithMetadata` events - reasoning chunks,
        step boundaries, tool-call notices and error payloads - which are
        **not** part of the answer and would otherwise be concatenated into it.
        Use :meth:`io_stream.get_response_generator` directly when those events
        are wanted.

        Returns:
            Complete answer string combining all answer chunks in the queue
        """
        builder = StringIO()
        async for item in self.io_stream.get_response_generator():
            if isinstance(item, str):
                builder.write(item)
            elif isinstance(item, MessageWithMetadata):
                continue
            elif isinstance(item, MessageContent):
                builder.write(str(item.get_content()))
        return builder.getvalue()

    def get_exception(self) -> BaseException | None:
        """
        Get exceptions that occurred during task execution

        Returns:
            BaseException | None: Returns exception object if an exception occurred during task execution, otherwise returns None
        """
        return self._err

    def is_running(self) -> bool:
        """
        Check if the task is running

        Returns:
            bool: Returns True if the task is running, otherwise returns False
        """
        return self._is_running

    def is_done(self) -> bool:
        """
        Check if the task has completed

        Returns:
            bool: Returns True if the task has completed, otherwise returns False
        """
        return self._is_done

    def get_snapshot(self) -> ChatObjectMeta:
        """Get a snapshot of the chat object

        Returns:
            Chat object metadata
        """
        return ChatObjectMeta.model_validate(self, from_attributes=True)

    # Entry point

    @monitoring
    async def _entry(self) -> None:
        """Call chat object to process messages"""
        await self.io_stream._wait_for_continue(SuspendEnum.ENTRY_POINT)
        if not self._is_running and not self._is_done:
            self._di_session.stream_id = uuid4().hex
            self._di_resp.usage = SessionUsageProxy(
                session_id=self.session_id,
                stream_id=self.stream_id,
                backend=self._di_ability.slot.billing,
            )
            logger.debug(f"Starting chat processing, stream ID:{self.stream_id}")

            try:
                self._is_running = True
                await self._chatman.add_chat_object(self)
                if not self._middleware:
                    await self._interpreter.run()
                else:
                    await self._middleware(self)
            finally:
                self._is_running = False
                self._is_done = True
                # Reject later offers and release any parked stop waiter before closing the stream.
                self._di_interaction.inbox.finish()
                try:
                    await self._di_interaction.inbox.flush_notices()
                finally:
                    try:
                        # Immediate stop skips on_post_process. Do not let a
                        # cancelled flush skip the remaining stream cleanup.
                        strategy = getattr(self._di_loop, "strategy", None)
                        closer = getattr(strategy, "aclose_peer_input", None)
                        if callable(closer):
                            try:
                                await cast(Awaitable[Any], closer())
                            except BaseException:
                                # Cleanup must not mask the run result.
                                logger.opt(exception=True).debug(
                                    "Closing the legacy peer input failed"
                                )
                        if self._di_resp.usage is not None:
                            self._di_resp.extra_usage = self._di_resp.usage.extra_total
                        try:
                            # Write an EOF to the output queue.
                            await self.io_stream.set_queue_done()
                        except TimeoutError:
                            logger.warning(
                                "Timeout while writing EOF to the queue, force overwrite."
                            )
                            self.io_stream._queue_done = True
                    finally:
                        self.end_at = datetime.now(utc)
                        self._chatman.release(self)
                        logger.debug("Chat event processing completed")

        else:
            raise RuntimeError(
                f"ChatObject of {self.stream_id} is already running or done"
            )

    # Private helpers

    def _prepare_send_messages(
        self,
    ) -> list:
        """Prepare message list to send to the chat model, including system prompt data and context.

        Returns:
            Prepared message list to send
        """
        logger.debug("Preparing messages to send..")
        train: Message[str] = Message[str].model_validate(self.train)
        data = self.data
        messages = [train, *copy.deepcopy(data.messages)]
        logger.debug(f"Messages preparation completed, total {len(messages)} messages")
        return messages


#  Retained workflow nodes


@Node(SuspendEnum.PRECOMPLE)
async def _pre_runner(
    chat_obj: ChatObject,
    wok: WorkingState,
    ab: AbilityState,
    input_ctx: GeneralInput,
    mem_ctx: MemoryContext,
):
    assert wok.context_wrap is not None, "Context wrap must be built before pre-runner"
    assert mem_ctx.memory is not None, "Memory must be loaded before pre-runner"
    logger.debug(
        f"Starting chat processing, sending message count: {len(wok.context_wrap)}"
    )

    logger.debug("Triggering matcher functions..")
    messages = wok.context_wrap
    chat_event = PreCompletionEvent(
        chat_object=chat_obj,
        user_input=input_ctx.user_input,
        original_context=messages,
    )
    assert ab.ability is not None, "Ability must be loaded before pre-runner"
    await MatcherManager.trigger_event(
        chat_event,
        ab.config,
        chat_obj,
        ab.preset,
        *chat_obj._hook_args,
        slot=ab.slot,
        exception_ignored=chat_obj._raised_exc,
        **chat_obj._hook_kwargs,
    )
    mem_ctx.memory.messages = chat_event.get_context_messages().unwrap(
        exclude_system=True
    )


@Node(SuspendEnum.STRATEGY_START)
def _prepare_strategy(
    chat_obj: ChatObject,
    agent: StrategyPayload,
    input_ctx: GeneralInput,
    ab: AbilityState,
    wok: WorkingState,
    session: SessionMetadata,
    resp: RespState,
    loop: AgentLoopState,
    intp: WorkflowInterpreter,
) -> None:
    """Build the strategy context for whichever category runs next.

    Only assembles data: the workflow decides which branch executes via
    ``is_agent_category`` / ``not_agent_category``, so this node has no control
    flow of its own. It stays in this module because it needs the live
    ``ChatObject`` as the strategy's lifecycle handle, and importing
    ``ChatObject`` from ``components`` would close an import cycle.
    """
    assert wok.context_wrap is not None, "Context wrap must be built before strategy"
    match agent.strategy.get_category():
        case "agent-mixed" | "agent":
            context = (
                SendMessageWrap.validate_messages(
                    [
                        input_ctx.train,
                        Message(role="user", content=input_ctx.user_input),
                    ]
                )
                if ab.config.function_config.use_minimal_context
                else wok.context_wrap.copy()
            )
        case "rag":
            context = SendMessageWrap.validate_messages(
                [
                    input_ctx.train,
                    Message(role="user", content=input_ctx.user_input),
                ]
            )
        case "workflow":
            context = wok.context_wrap.copy()
        case _:
            raise RuntimeError("Invalid agent strategy")
    loop.stg_ctx = build_strategy_context(
        user_input=input_ctx.user_input,
        original_context=context,
        chat_object=chat_obj,
        preset=ab.preset,
        config=ab.config,
        tools_manager=ab.ability.tools if ab.ability else None,
        io_stream=intp.object_io,
        train_content=input_ctx.train.content,
        stream_id=session.stream_id,
        usage=resp.usage,
    )


@Node(SuspendEnum.COMPLE)
async def _post_runner(
    chat_obj: ChatObject,
    wok: WorkingState,
    ab: AbilityState,
    input_ctx: GeneralInput,
    mem_ctx: MemoryContext,
    resp: RespState,
):
    assert wok.context_wrap is not None, "Context wrap must be set before post-runner"
    assert resp.response is not None, "Response must be set before post-runner"
    assert mem_ctx.memory is not None, "Memory must be loaded before post-runner"
    assert ab.ability is not None, "Ability must be loaded before post-runner"
    logger.debug("Triggering chat events..")
    # Completion hooks and memory have a text contract, even on image-only turns.
    answer = resp.response.content or resp.response.refusal or ""
    chat_event = CompletionEvent(
        input_ctx.user_input,
        wok.context_wrap,
        chat_obj,
        answer,
        resp.response.reasoning_content,
    )
    await chat_obj.io_stream._wait_for_continue(SuspendEnum.COMPLE)
    await MatcherManager.trigger_event(
        chat_event,
        ab.config,
        chat_obj,
        ab.preset,
        *chat_obj._hook_args,
        slot=ab.slot,
        exception_ignored=chat_obj._raised_exc,
        **chat_obj._hook_kwargs,
    )
    if (answer, resp.response.reasoning_content) != (
        chat_event.model_response,
        chat_event.model_reasoning,
    ):
        # A hook (including the leak guard) replaced the answer. Never expose
        # the old text through a second representation such as token logprobs.
        resp.response.content = chat_event.model_response
        resp.response.reasoning_content = chat_event.model_reasoning
        resp.response.reasoning_signature = None
        resp.response.raw_response = None
        resp.response.output_items = None
        resp.response.logprobs = None
        resp.response.refusal = None
        resp.response.annotations = None
        resp.response.citations = None
    wok.context_wrap.append(
        Message[str](
            content=chat_event.model_response,
            role="assistant",
        )
    )
    logger.debug(
        f"Added assistant response to memory, current message count: {len(wok.context_wrap)}"
    )
    assert wok.context_wrap is not None
    mem_ctx.memory.messages = wok.context_wrap.unwrap(True)
    logger.debug("Chat processing completed")


# pre-compile workflows — component nodes + retained local nodes
_single_call = SINGLE_STRATEGY_CALL(fallback_on_fail=False)

# Legacy single-call agent loop (one ``single_execute`` per iteration).
AGENT_BLOCK: NodeCompose = (
    AGENT_ENTRY.as_compose()
    >> WHILE(_single_call).ACTION(REACT_COUNTER)
    >> AGENT_POST_PROCESS
)

# Native step loop: one task iteration is one Step, driven by ``STEP_BODY``.
STEP_AGENT_BLOCK: NodeCompose = (
    AGENT_ENTRY.as_compose()
    >> NATIVE_DO(STEP_BODY).WHILE(task_cond)
    >> AGENT_POST_PROCESS
)

# Strategy dispatch is workflow control flow, not Python: the agent block and the inline runner are two guarded branches, each skipped when its predicate is false. Normalize before compact so the summary reads text, and compact before rendering so the new summary reaches the system instruction of the request it was computed for.
_workflow: NodeCompose = (
    LOAD_STATE.as_compose()
    >> NORMALIZE_MESSAGES
    >> NATIVE_IF(should_manage_context, MANAGE_CONTEXT)
    >> JINJA2_RENDER
    >> BUILD_MESSAGE
    >> _pre_runner
    >> _prepare_strategy
    >> NATIVE_IF(is_agent_category, AGENT_BLOCK)
    >> NATIVE_IF(not_agent_category, RUN_INLINE_STRATEGY)
    >> LLM_COMPLETION
    >> _post_runner
    >> COMMIT_MEMORY
)
_workflow_rendered = _workflow.render()

# Native step-loop variant: same outer shell, NATIVE_DO step loop inside.
_step_workflow: NodeCompose = (
    LOAD_STATE.as_compose()
    >> NORMALIZE_MESSAGES
    >> NATIVE_IF(should_manage_context, MANAGE_CONTEXT)
    >> JINJA2_RENDER
    >> BUILD_MESSAGE
    >> _pre_runner
    >> _prepare_strategy
    >> NATIVE_IF(is_agent_category, STEP_AGENT_BLOCK)
    >> NATIVE_IF(not_agent_category, RUN_INLINE_STRATEGY)
    >> LLM_COMPLETION
    >> _post_runner
    >> COMMIT_MEMORY
)
step_workflow_rendered = _step_workflow.render()
_step_workflow_rendered = step_workflow_rendered

__all__ = [
    "AGENT_BLOCK",
    "STEP_AGENT_BLOCK",
    "ChatObject",
    "_step_workflow_rendered",
    "_workflow_rendered",
    "step_workflow_rendered",
]
