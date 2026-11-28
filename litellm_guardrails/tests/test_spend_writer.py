"""Unit boundaries for bounded PostgreSQL 40001 spend INSERT retries."""

import pytest

from litellm_guardrails import spend_writer


class _SerializationError(Exception):
    pass


@pytest.fixture(autouse=True)
def serialization_classification(monkeypatch):
    monkeypatch.setattr(
        spend_writer, "is_serialization_failure", lambda error: isinstance(error, _SerializationError),
    )
    sleeps = []

    async def record_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(spend_writer.asyncio, "sleep", record_sleep)
    return sleeps


@pytest.mark.asyncio
async def test_single_serialization_failure_retries_identical_rows(serialization_classification):
    rows = (
        {"request_id": "a", "startTime": "unchanged"},
        {"request_id": "b", "startTime": "unchanged"},
    )
    calls = []

    async def insert(_repository, actual_rows, *, write_spend_logs=True):
        calls.append((actual_rows, write_spend_logs))
        if len(calls) == 1:
            raise _SerializationError("40001")
        return len(actual_rows)

    result = await spend_writer.insert_with_serialization_retries(insert, object(), rows)

    assert result == 2
    assert calls == [(rows, True), (rows, True)]
    assert serialization_classification == [0.05]


@pytest.mark.asyncio
async def test_non_serialization_failure_is_not_retried():
    calls = 0

    async def insert(_repository, _rows, *, write_spend_logs=True):
        nonlocal calls
        calls += 1
        raise ValueError("bad row")

    with pytest.raises(ValueError, match="bad row"):
        await spend_writer.insert_with_serialization_retries(insert, object(), ({"request_id": "a"},))
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_budget_is_bounded_and_preserves_failed_subset(serialization_classification):
    rows = ({"request_id": "a"}, {"request_id": "b"})
    calls = []

    async def insert(_repository, actual_rows, *, write_spend_logs=True):
        calls.append(actual_rows)
        raise _SerializationError("40001")

    with pytest.raises(spend_writer.SpendLogSerializationRetriesExhausted) as caught:
        await spend_writer.insert_with_serialization_retries(insert, object(), rows)

    assert calls == [rows] * 4
    assert caught.value.unwritten_rows == rows
    assert serialization_classification == [0.05, 0.1, 0.2]


@pytest.mark.asyncio
async def test_mixed_rows_retry_only_uncommitted_ledger_component():
    legacy = ({"request_id": "legacy"},)
    ledger = ({"request_id": "ledger", "accounting_payload": "{}", "accounting_delivery_id": "delivery"},)
    calls = []

    async def insert(_repository, actual_rows, *, write_spend_logs=True):
        calls.append(actual_rows)
        if "accounting_payload" in actual_rows[0] and len(calls) == 2:
            raise _SerializationError("40001")
        return len(actual_rows)

    result = await spend_writer.insert_with_serialization_retries(insert, object(), legacy + ledger)

    assert result == 2
    assert calls == [legacy, ledger, ledger]


@pytest.mark.asyncio
async def test_mixed_rows_still_attempt_ledger_after_legacy_exhaustion():
    legacy = ({"request_id": "legacy"},)
    ledger = ({"request_id": "ledger", "accounting_payload": "{}"},)
    calls = []

    async def insert(_repository, actual_rows, *, write_spend_logs=True):
        calls.append(actual_rows)
        if "accounting_payload" not in actual_rows[0]:
            raise _SerializationError("40001")
        return len(actual_rows)

    with pytest.raises(spend_writer.SpendLogSerializationRetriesExhausted) as caught:
        await spend_writer.insert_with_serialization_retries(insert, object(), legacy + ledger)

    assert calls == [legacy] * 4 + [ledger]
    assert caught.value.unwritten_rows == legacy


@pytest.mark.asyncio
async def test_mixed_rows_report_every_unwritten_component():
    legacy = ({"request_id": "legacy"},)
    ledger = ({"request_id": "ledger", "accounting_payload": "{}"},)
    calls = []

    async def insert(_repository, actual_rows, *, write_spend_logs=True):
        calls.append(actual_rows)
        raise _SerializationError("40001")

    with pytest.raises(spend_writer.SpendLogSerializationRetriesExhausted) as caught:
        await spend_writer.insert_with_serialization_retries(insert, object(), legacy + ledger)

    assert calls == [legacy] * 4 + [ledger] * 4
    assert caught.value.unwritten_rows == legacy + ledger


def test_accounting_only_rescue_is_not_another_dropped_request_row():
    rows = (
        {"request_id": "full"},
        {"request_id": "charge-only", "accounting_log_disabled": True},
    )

    assert spend_writer._request_log_row_count(rows) == 1


def test_strict_queue_budget_also_bounds_a_single_row():
    rows = ({"request_id": "oversized"},)

    def stock_budget(actual_rows, queued_bytes, _max_bytes):
        # LiteLLM deliberately keeps the newest row even over budget.
        return actual_rows, queued_bytes

    kept, size = spend_writer._strict_queue_budget(
        rows, 100, 10, row_bytes=lambda _row: 100, within_budget=stock_budget,
    )

    assert kept == ()
    assert size == 0
