"""Regression tests for the billing ledger scope persisted by COMMIT_MEMORY.

The persisted ``MemoryModel.billing`` used to accumulate every provider
request a session ever made, so a long-lived session kept growing the JSON
column until a commit exceeded the database packet limit. The commit node must
now persist the current run's ledger only.
"""

from __future__ import annotations

import pytest

from amrita_core.base.backend import BackendSlots
from amrita_core.builtins.backends import LegacyBackend
from amrita_core.components.process import COMMIT_MEMORY
from amrita_core.config import AmritaConfig
from amrita_core.contexts import (
    AbilityState,
    DatabackendOptions,
    MemoryContext,
    RespState,
    SessionMetadata,
)
from amrita_core.types.billing import BillingRecord
from amrita_core.types.memory import MemoryModel
from amrita_core.types.response import UniResponseUsage
from amrita_core.usage import SessionUsageProxy


def _legacy_state() -> tuple[LegacyBackend, AbilityState]:
    backend = LegacyBackend()
    slot = BackendSlots(ability=backend, memory=backend, billing=backend)
    return backend, AbilityState(config=AmritaConfig(), slot=slot)


def _record(proxy: SessionUsageProxy, tokens: int, model: str) -> None:
    proxy.record(
        UniResponseUsage(
            prompt_tokens=tokens,
            completion_tokens=1,
            total_tokens=tokens + 1,
        ),
        model=model,
    )


@pytest.mark.asyncio
async def test_commit_memory_replaces_persisted_ledger() -> None:
    backend, ability = _legacy_state()
    history = [
        BillingRecord(
            model="old-model",
            prompt_tokens=10,
            completion_tokens=1,
            total_tokens=11,
            stream_id="run-1",
        ),
        BillingRecord(
            model="old-model",
            prompt_tokens=20,
            completion_tokens=2,
            total_tokens=22,
            stream_id="run-1",
        ),
    ]
    mem = MemoryContext(memory=MemoryModel(billing=list(history)))
    proxy = SessionUsageProxy(session_id="session", stream_id="run-2")
    _record(proxy, 30, "new-model")

    await COMMIT_MEMORY.func(
        opt=DatabackendOptions(),
        ability=ability,
        meta=SessionMetadata(session_id="session"),
        mem=mem,
        resp=RespState(usage=proxy),
    )  # pyright: ignore[reportGeneralTypeIssues]

    assert backend._memory.billing == proxy.records
    assert [r.stream_id for r in backend._memory.billing] == ["run-2"]
    assert all(r.model == "new-model" for r in backend._memory.billing)


@pytest.mark.asyncio
async def test_commit_memory_clears_ledger_without_current_run_records() -> None:
    backend, ability = _legacy_state()
    mem = MemoryContext(
        memory=MemoryModel(
            billing=[
                BillingRecord(
                    model="old-model",
                    prompt_tokens=1,
                    completion_tokens=1,
                    total_tokens=2,
                    stream_id="run-1",
                )
            ]
        )
    )

    await COMMIT_MEMORY.func(
        opt=DatabackendOptions(),
        ability=ability,
        meta=SessionMetadata(session_id="session"),
        mem=mem,
        resp=RespState(),
    )  # pyright: ignore[reportGeneralTypeIssues]

    assert backend._memory.billing == []


@pytest.mark.asyncio
async def test_commit_memory_skip_keeps_ledger_untouched() -> None:
    backend, ability = _legacy_state()
    history = [
        BillingRecord(
            model="old-model",
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            stream_id="run-1",
        )
    ]
    mem = MemoryContext(memory=MemoryModel(billing=list(history)))
    proxy = SessionUsageProxy(session_id="session", stream_id="run-2")
    _record(proxy, 5, "new-model")

    await COMMIT_MEMORY.func(
        opt=DatabackendOptions(skip_memory_commit=True),
        ability=ability,
        meta=SessionMetadata(session_id="session"),
        mem=mem,
        resp=RespState(usage=proxy),
    )  # pyright: ignore[reportGeneralTypeIssues]

    assert mem.memory is not None
    assert mem.memory.billing == history
    assert backend._memory.billing == []
