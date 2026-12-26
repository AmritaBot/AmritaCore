"""Interaction demo: offer a message mid-turn and stop gracefully.

Demonstrates the session-level interaction API:

- ``chat.interaction.offer()`` parks one message; it is inserted into the
  context as a plain ``user`` message at the next drain point (no marker).
- ``chat.interaction.revoke()`` withdraws a pending message.
- ``chat.interaction.request_stop("graceful")`` parks the interpreter on the
  step-boundary suspend point and then ends the turn after wind-down, so the
  context is still committed. ``"immediate"`` cancels the turn instead.

The message offered before ``begin()`` is visible to the first Step. The one
offered while the agent works becomes visible between tool rounds (step
workflow) or before the next round (legacy workflow).

Talks to any OpenAI-compatible endpoint: ``API_BASE_URL``/``API_MODEL``
select the provider (DeepSeek is just the default example), while the
adapter (protocol) stays the framework default.

Usage: API_KEY=... API_BASE_URL=... API_MODEL=... python demo/peer_push_demo.py
"""

import asyncio
import os

BASE_URL = os.environ.get("API_BASE_URL", "https://api.deepseek.com")
MODEL = os.environ.get("API_MODEL", "deepseek-v4-flash")


def build_config():
    from amrita_core.config import AmritaConfig, FunctionConfig

    return AmritaConfig(
        function_config=FunctionConfig(
            agent_tool_call_limit=8,
        )
    )


async def run() -> None:
    from amrita_core import create_agent, minimal_init
    from amrita_core.chatmanager import _step_workflow_rendered

    await minimal_init(build_config())
    agent = create_agent(
        base_url=BASE_URL,
        api_key=os.environ["API_KEY"],
        model=MODEL,
        model_config={"stream": True, "temperature": 0.3},
        config=build_config(),
    )
    chat = agent.get_chatobject(
        "Search the web for what AmritaCore is, then compute 17*3.",
        workflow=_step_workflow_rendered,
    )

    # Offer BEFORE the run starts: drained at the first Step boundary.
    await chat.interaction.offer(
        "IMPORTANT: end your final answer with the exact line: [inbox-acked]",
        metadata={"channel": "demo"},
    )

    async def offer_mid_run() -> None:
        # Drained between tool rounds; a newer offer replaces the pending one.
        await asyncio.sleep(2.0)
        result = await chat.interaction.offer(
            "mid-run note: keep the answer short", metadata={"channel": "demo"}
        )
        print(f"\n[mid-run offer accepted={result.accepted}]", flush=True)

    async def stop_mid_run() -> None:
        # Graceful: ends after the next Step boundary, keeping the committed context.
        await asyncio.sleep(8.0)
        if not chat.is_done():
            stop = await chat.interaction.request_stop("graceful")
            print(f"\n[graceful stop: {stop.to_public()}]", flush=True)

    tasks = [
        asyncio.create_task(offer_mid_run()),
        asyncio.create_task(stop_mid_run()),
    ]
    print("--- stream ---")
    try:
        async with chat.begin():
            async for msg in chat.io_stream.get_response_generator():
                if isinstance(msg, str):
                    print(msg, end="", flush=True)
                else:
                    content = getattr(msg, "content", None)
                    if content:
                        print(
                            f"\n[meta:{getattr(msg, 'metadata', None)}] {content}",
                            flush=True,
                        )
    finally:
        await asyncio.gather(*tasks, return_exceptions=True)

    print("\n--- done ---")
    rs = chat._di_loop.run_state
    if rs is not None:
        print(
            f"steps={rs.step_index} phase={rs.current_phase} simple_mode={rs.simple_mode}"
        )


if __name__ == "__main__":
    asyncio.run(run())
