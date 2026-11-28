"""Bounded PostgreSQL serialization retries for the pinned LiteLLM spend writer.

LiteLLM 1.111.0 recognizes PostgreSQL 40P01 but not 40001 as transient.  The
repository-level retry keeps an already committed sibling statement out of the
retry.  Mixed legacy/ledger calls are split so a ledger retry cannot resend a
legacy INSERT that committed before the ledger transaction failed.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import logging
from typing import Any, Awaitable, Callable, Mapping, Sequence

from litellm_guardrails.metrics import (
    SPEND_LOG_CHARGES_DROPPED,
    SPEND_LOG_QUEUE_BYTES,
    SPEND_LOG_ROWS_DROPPED,
    SPEND_LOG_SERIALIZATION_EXHAUSTED,
    SPEND_LOG_SERIALIZATION_RETRIES,
)


logger = logging.getLogger(__name__)
MAX_SERIALIZATION_RETRIES = 3
RETRY_BASE_DELAY_SECONDS = 0.05
_DROP_REASON = ContextVar("spend_log_drop_reason", default="postgres_rejected")


class SpendLogSerializationRetriesExhausted(RuntimeError):
    """The unchanged subset of a repository call still could not be written."""

    def __init__(self, unwritten_rows: Sequence[Mapping[str, object]]):
        super().__init__(
            f"spend-log INSERT exhausted {MAX_SERIALIZATION_RETRIES} PostgreSQL 40001 retries"
        )
        self.unwritten_rows = tuple(unwritten_rows)


def is_serialization_failure(error: Exception) -> bool:
    from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler

    return PrismaDBExceptionHandler.postgres_sqlstate(error) == "40001"


async def _insert_part_with_retries(
    original_insert: Callable[..., Awaitable[int]],
    repository: Any,
    rows: Sequence[Mapping[str, object]],
    *,
    write_spend_logs: bool,
) -> int:
    for attempt in range(MAX_SERIALIZATION_RETRIES + 1):
        try:
            return await original_insert(repository, rows, write_spend_logs=write_spend_logs)
        except Exception as error:
            if not is_serialization_failure(error):
                raise
            if attempt >= MAX_SERIALIZATION_RETRIES:
                SPEND_LOG_SERIALIZATION_EXHAUSTED.inc()
                raise SpendLogSerializationRetriesExhausted(rows) from error
            SPEND_LOG_SERIALIZATION_RETRIES.inc()
            delay = RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
            logger.warning(
                "Retrying spend-log INSERT after PostgreSQL 40001: retry=%d/%d rows=%d delay=%.3f",
                attempt + 1,
                MAX_SERIALIZATION_RETRIES,
                len(rows),
                delay,
            )
            await asyncio.sleep(delay)
    raise AssertionError("unreachable serialization retry state")


async def insert_with_serialization_retries(
    original_insert: Callable[..., Awaitable[int]],
    repository: Any,
    rows: Sequence[Mapping[str, object]],
    *,
    write_spend_logs: bool = True,
) -> int:
    """Retry one unchanged repository component, never an outer flush."""
    legacy = tuple(row for row in rows if "accounting_payload" not in row)
    ledger = tuple(row for row in rows if "accounting_payload" in row)
    # Upstream writes these components in this order. Splitting only mixed
    # calls preserves that behavior and makes the retry boundary exact.
    parts = (legacy, ledger) if legacy and ledger else (tuple(rows),)
    inserted = 0
    unwritten = []
    for part in parts:
        try:
            inserted += await _insert_part_with_retries(
                original_insert, repository, part, write_spend_logs=write_spend_logs,
            )
        except SpendLogSerializationRetriesExhausted as error:
            # A legacy failure must not silently skip independent ledger rows.
            # Attempt that component once under its own budget, then report all
            # subsets which remain unwritten to the bounded-loss handler.
            unwritten.extend(error.unwritten_rows)
    if unwritten:
        raise SpendLogSerializationRetriesExhausted(unwritten)
    return inserted


def _request_log_row_count(rows) -> int:
    return sum(row.get("accounting_log_disabled") is not True for row in rows)


def _strict_queue_budget(rows, queued_bytes, max_bytes, *, row_bytes, within_budget):
    """Unlike LiteLLM's newest-row exception, enforce the cap on every row."""
    kept, kept_bytes = within_budget(rows, queued_bytes, max_bytes)
    kept = tuple(kept)
    while kept and kept_bytes > max_bytes:
        kept_bytes -= row_bytes(kept[0])
        kept = kept[1:]
    return kept, max(0, kept_bytes)


def install_spend_writer_retry() -> None:
    from litellm.proxy import utils as proxy_utils
    from litellm.repositories.table_repositories import SpendLogsRepository

    if getattr(SpendLogsRepository, "_ru_spend_retry_installed", False):
        return
    original_insert = SpendLogsRepository.insert_with_deliveries

    async def observed_insert(repository, rows, *, write_spend_logs=True):
        return await insert_with_serialization_retries(
            SpendLogsRepository._ru_spend_retry_original,
            repository,
            rows,
            write_spend_logs=write_spend_logs,
        )

    SpendLogsRepository.insert_with_deliveries = observed_insert
    SpendLogsRepository._ru_spend_retry_original = original_insert
    SpendLogsRepository._ru_spend_retry_installed = True

    from litellm.proxy.db.exception_handler import PrismaDBExceptionHandler

    async def observed_charge_rescue(repo, rows):
        """Mirror native rescue and count only final, not requeued, losses."""
        charged = tuple(
            proxy_utils.accounting_only_spend_log(row)
            for row in rows if proxy_utils._carries_a_charge(row)
        )
        if not charged:
            # Native callers reach this helper only after deciding to drop rows.
            SPEND_LOG_ROWS_DROPPED.labels(reason=_DROP_REASON.get()).inc(_request_log_row_count(rows))
            return
        try:
            await repo.insert_with_deliveries(charged)
        except Exception as error:
            final = (
                isinstance(error, SpendLogSerializationRetriesExhausted)
                or PrismaDBExceptionHandler.is_rejected_row_error(error)
                or isinstance(error, (UnicodeEncodeError, proxy_utils.RejectedSpendLogRow))
            )
            if not final:
                # Native outer handling requeues the original full rows; they
                # are not losses yet and must not inflate counters per pass.
                raise
            SPEND_LOG_ROWS_DROPPED.labels(reason=_DROP_REASON.get()).inc(_request_log_row_count(rows))
            SPEND_LOG_CHARGES_DROPPED.labels(reason=_DROP_REASON.get()).inc(len(charged))
            proxy_utils.spend_log_error(
                "Spend tracking - could not keep the charges of %d dropped spend log rows. error=%s",
                len(charged),
                str(error),
                exc=error,
            )
        else:
            SPEND_LOG_ROWS_DROPPED.labels(reason=_DROP_REASON.get()).inc(_request_log_row_count(rows))

    proxy_utils._keep_charges_of_dropped_logs = observed_charge_rescue
    original_isolated_insert = proxy_utils._create_spend_logs_with_poison_isolation

    async def isolated_insert_with_bounded_loss(repo, rows, failure_budget):
        try:
            return await original_isolated_insert(repo, rows, failure_budget)
        except SpendLogSerializationRetriesExhausted as error:
            dropped = error.unwritten_rows
            logger.error(
                "Dropping spend-log rows after bounded PostgreSQL 40001 retries: rows=%d retries=%d",
                len(dropped),
                MAX_SERIALIZATION_RETRIES,
            )
            token = _DROP_REASON.set("serialization_exhausted")
            try:
                await proxy_utils._keep_charges_of_dropped_logs(repo, dropped)
            except Exception as rescue_error:
                # This path already exhausted serialization retries. A failed
                # final rescue is a real accounting loss; siblings still run.
                charged = tuple(row for row in dropped if proxy_utils._carries_a_charge(row))
                SPEND_LOG_ROWS_DROPPED.labels(reason="serialization_exhausted").inc(
                    _request_log_row_count(dropped)
                )
                SPEND_LOG_CHARGES_DROPPED.labels(reason="serialization_exhausted").inc(len(charged))
                logger.error(
                    "Dropping accounting charges after failed final rescue: rows=%d error_type=%s",
                    len(charged),
                    type(rescue_error).__name__,
                )
            finally:
                _DROP_REASON.reset(token)
            return failure_budget

    proxy_utils._create_spend_logs_with_poison_isolation = isolated_insert_with_bounded_loss

    original_dequeue = proxy_utils.dequeue_spend_logs
    original_queue_budget = proxy_utils.spend_log_queue_within_budget

    async def bounded_enqueue(
        prisma_client, logs, *, at_head=False, max_bytes=proxy_utils.SPEND_LOG_QUEUE_MAX_BYTES,
    ):
        """Apply the byte budget after accounting-only rescue as well."""
        added = sum(proxy_utils.spend_log_row_bytes(row) for row in logs)
        async with prisma_client._spend_log_transactions_lock:
            queued = (
                tuple(logs) + tuple(prisma_client.spend_log_transactions)
                if at_head
                else tuple(prisma_client.spend_log_transactions) + tuple(logs)
            )
            def budget(rows, size):
                return _strict_queue_budget(
                    rows, size, max_bytes,
                    row_bytes=proxy_utils.spend_log_row_bytes,
                    within_budget=original_queue_budget,
                )

            kept, kept_bytes = budget(
                queued, proxy_utils.PrismaClient.spend_log_queue_bytes + added,
            )
            evicted = queued[: len(queued) - len(kept)]
            rescued = tuple(
                proxy_utils.accounting_only_spend_log(row)
                for row in evicted if proxy_utils._carries_a_charge(row)
            )
            combined = (*rescued, *kept)
            combined_bytes = kept_bytes + sum(proxy_utils.spend_log_row_bytes(row) for row in rescued)
            bounded, bounded_bytes = budget(combined, combined_bytes)
            # Both budget passes retain a suffix. Derive losses from the
            # surviving accounting-only prefix and full-row suffix so one
            # discarded request is never counted as two lost charges.
            surviving_rescued = min(len(rescued), len(bounded))
            surviving_full = bounded[surviving_rescued:]
            rows_dropped = sum(
                row.get("accounting_log_disabled") is not True for row in queued
            ) - sum(
                row.get("accounting_log_disabled") is not True for row in surviving_full
            )
            total_charges = sum(proxy_utils._carries_a_charge(row) for row in queued)
            surviving_charges = surviving_rescued + sum(
                proxy_utils._carries_a_charge(row) for row in surviving_full
            )
            charges_dropped = total_charges - surviving_charges
            prisma_client.spend_log_transactions[:] = bounded
            proxy_utils.PrismaClient.spend_log_queue_bytes = bounded_bytes
        if rows_dropped:
            SPEND_LOG_ROWS_DROPPED.labels(reason="queue_overflow").inc(rows_dropped)
        if charges_dropped:
            SPEND_LOG_CHARGES_DROPPED.labels(reason="queue_overflow").inc(charges_dropped)
        if rows_dropped or charges_dropped:
            proxy_utils.verbose_proxy_logger.error(
                "Spend tracking - spend log queue is at its %d byte budget; dropped %d request logs "
                "and %d rescued charges",
                max_bytes,
                rows_dropped,
                charges_dropped,
            )
        SPEND_LOG_QUEUE_BYTES.set(bounded_bytes)

    async def observed_dequeue(prisma_client, *args, **kwargs):
        try:
            return await original_dequeue(prisma_client, *args, **kwargs)
        finally:
            SPEND_LOG_QUEUE_BYTES.set(prisma_client.spend_log_queue_bytes)

    proxy_utils.enqueue_spend_logs = bounded_enqueue
    proxy_utils.dequeue_spend_logs = observed_dequeue
    for reason in ("postgres_rejected", "serialization_exhausted", "queue_overflow"):
        SPEND_LOG_ROWS_DROPPED.labels(reason=reason).inc(0)
        SPEND_LOG_CHARGES_DROPPED.labels(reason=reason).inc(0)
    SPEND_LOG_QUEUE_BYTES.set(0)


__all__ = [
    "MAX_SERIALIZATION_RETRIES",
    "SpendLogSerializationRetriesExhausted",
    "insert_with_serialization_retries",
    "install_spend_writer_retry",
    "is_serialization_failure",
]
