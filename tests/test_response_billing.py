"""Normalized provider counters round-trip through the run ledger."""

from amrita_core.types.billing import BillingRecord
from amrita_core.types.response import UniResponseUsage
from amrita_core.usage import SessionUsageProxy


def test_billing_preserves_usage_breakdown_without_double_counting():
    counters = {
        "cache_hit": 12,
        "cache_creation": 6,
        "cache_miss": 88,
        "cache_creation_5m": 2,
        "cache_creation_1h": 4,
        "reasoning_tokens": 9,
        "audio_input_tokens": 7,
        "audio_output_tokens": 6,
        "image_input_tokens": 10,
        "image_output_tokens": 13,
        "accepted_prediction_tokens": 5,
        "rejected_prediction_tokens": 0,
    }
    sample = UniResponseUsage.model_validate(
        {
            "prompt_tokens": 100,
            "completion_tokens": 40,
            "total_tokens": 140,
            **counters,
            "server_tool_usage": {"search": 1, "fetch": 0},
            "details": {"private": "not for storage"},
        }
    )
    ledger = SessionUsageProxy("session", "run")
    ledger.record(sample, request_id="req-1", response_id="resp-1")
    record = ledger.records[0]
    stored = record.model_dump_json()
    assert "private" not in stored
    restored = BillingRecord.model_validate_json(stored)
    assert restored.request_id == "req-1"
    assert restored.response_id == "resp-1"
    for key, count in counters.items():
        assert getattr(restored, key) == count

    sample.server_tool_usage = {"search": 3, "code": 2}
    ledger.record(sample)
    ledger.record(
        UniResponseUsage(prompt_tokens=4, completion_tokens=2, total_tokens=6)
    )
    total = ledger.extra_total
    assert (total.prompt_tokens, total.completion_tokens, total.total_tokens) == (
        204,
        82,
        286,
    )
    assert total.server_tool_usage == {"search": 4, "fetch": 0, "code": 2}
    for key, count in counters.items():
        assert getattr(total, key) == count * 2


def test_legacy_record_and_explicit_zero_are_distinct():
    old = BillingRecord.model_validate({"prompt_tokens": 7, "total_tokens": 7})
    assert "response_id" not in old.model_dump()
    assert "reasoning_tokens" not in old.model_dump()
    ledger = SessionUsageProxy("session", "run", records=[old])
    original = ledger.extra_total.model_dump(exclude_none=True)
    assert "reasoning_tokens" not in original
    assert "server_tool_usage" not in original
    ledger.record(
        UniResponseUsage(
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            reasoning_tokens=0,
            server_tool_usage={},
        )
    )
    assert ledger.extra_total.reasoning_tokens == 0
    assert ledger.extra_total.server_tool_usage == {}
    assert ledger.extra_total.total_tokens == 9
