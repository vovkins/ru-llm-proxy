#!/usr/bin/env python3
"""Compare guardrail spend logging on identical, isolated open-loop loads.

The three application revisions are built from detached worktrees. The load
configuration, mock provider/analyzer and this driver always come from the
current checkout. Only synthetic input is used; request/response content and
keys are never written to reports. Requires an explicitly authorized local run:

    python3 tests/load/guardrail_spend_compare.py --allow-load \
      --output-dir /absolute/path/to/results
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import datetime as dt
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import threading
import time
import urllib.error
import urllib.request

from load_support import (
    bounded_error_token,
    extract_output_text,
    percentile,
    stream_delta,
    synthetic_text,
)
from sample_metrics import cpu_interval, cpu_stat_sample, percentage


ROOT = Path(__file__).resolve().parents[2]
LOAD_DIR = ROOT / "tests" / "load"
BASE_COMPOSE = LOAD_DIR / "docker-compose.yml"
LOAD_CONFIG = LOAD_DIR / "litellm-config.guardrail-spend.yaml"
MOCK_PROVIDER = ROOT / "tests" / "e2e" / "mock_openai_upstream.py"
MASTER_KEY = "sk-load-test-master"
PII_BLOCKED_MESSAGE = "Request contains personal data and was blocked by PII policy."
MAX_SCHEDULED_START_DELAY_MS = 500.0
PROXY_BATCH_WRITE_SECONDS = 10
PROXY_BATCH_WRITE_JITTER_SECONDS = 5
SCHEDULER_FENCE_SECONDS = PROXY_BATCH_WRITE_SECONDS + PROXY_BATCH_WRITE_JITTER_SECONDS + 1
CARD_UPDATE_QUIET_SECONDS = 2.0
DEFAULT_REVISIONS = ("main=main", "before=374bf71", "fixed=HEAD")
PROFILES = ("steady", "responses-burst", "early-refusals")
SAFE_LABEL = re.compile(r"[a-z][a-z0-9-]{0,30}")
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class Revision:
    label: str
    requested: str
    sha: str = ""
    source: Path | None = None
    image: str = ""
    image_id: str = ""


@dataclass(frozen=True)
class RequestSpec:
    profile: str
    index: int
    api: str
    stream: bool
    offset: float
    payload: dict
    expected_marker: str
    expected_status: int
    expected_error: str = ""


class DockerStatsSampler:
    """Sample only Docker resources; never issue SQL during the load window."""

    def __init__(self, container_id: str) -> None:
        self.container_id = container_id
        self.samples: list[dict] = []
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_args) -> None:
        self._stopped.set()
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while not self._stopped.is_set():
            started = time.monotonic()
            try:
                raw = capture([
                    "docker", "stats", "--no-stream", "--format", "{{json .}}",
                    self.container_id,
                ], timeout=30)
                value = json.loads(raw)
                self.samples.append({
                    "at": time.monotonic(),
                    "cpu_percent": percentage(value.get("CPUPerc")),
                    "memory": value.get("MemUsage", ""),
                })
            except (OSError, ValueError, subprocess.SubprocessError):
                self.samples.append({"at": time.monotonic(), "unavailable": True})
            self._stopped.wait(max(0.0, 1.0 - (time.monotonic() - started)))

    def summary(self) -> dict:
        cpu = [row["cpu_percent"] for row in self.samples if "cpu_percent" in row]
        return {
            "sample_count": len(self.samples),
            "unavailable_sample_count": sum("cpu_percent" not in row for row in self.samples),
            "mean_cpu_percent": round(statistics.fmean(cpu), 3) if cpu else None,
            "p95_cpu_percent": percentile(cpu, 0.95),
            "peak_cpu_percent": round(max(cpu), 3) if cpu else None,
        }


def capture(command: list[str], *, timeout: float = 30, env: dict | None = None) -> str:
    return subprocess.run(
        command, check=True, capture_output=True, text=True, timeout=timeout, env=env,
    ).stdout.strip()


def checked(command: list[str], *, timeout: float = 600, env: dict | None = None) -> None:
    subprocess.run(command, check=True, timeout=timeout, env=env)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_lsn(value: str) -> int:
    high, low = value.split("/", 1)
    return (int(high, 16) << 32) + int(low, 16)


def integer(value: object) -> int:
    if value is None:
        return 0
    return int(float(value))


def ratio(value: int | float, count: int) -> float:
    return round(value / count, 6) if count else 0.0


def build_specs(
    profile: str, *, count: int, duration: float, units: int, serial_start: int = 0,
) -> list[RequestSpec]:
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile}")
    specs = []
    for index in range(count):
        if profile == "responses-burst":
            api, stream, spread = "responses", True, 0.0
        elif profile == "early-refusals":
            api, stream, spread = "chat", False, duration
        else:
            api = "chat" if index % 2 == 0 else "responses"
            stream = (index // 2) % 2 == 1
            spread = duration
        offset = spread * index / (count - 1) if count > 1 else 0.0
        marker = (
            f"loaduser{index % 32:04d}-wave{serial_start:010d}-"
            f"request{index:03d}@example.test"
        )
        text = synthetic_text(
            units, marker=marker, seed=serial_start + index,
            unique_nonce=f"{serial_start:06d}{index:06d}",
        )
        payload = {
            "model": "mock-chat" if api == "chat" else "mock-responses",
            "stream": stream,
        }
        if api == "chat":
            payload["messages"] = [{"role": "user", "content": text}]
        else:
            payload["input"] = text
        expected_status, expected_error = 200, ""
        if profile == "early-refusals":
            payload["guardrails"] = ["load-block"]
            expected_status, expected_error = 422, "pii_blocked"
        else:
            payload["guardrails"] = ["load-mask"]
        specs.append(RequestSpec(
            profile=profile, index=index, api=api, stream=stream, offset=offset,
            payload=payload, expected_marker=marker,
            expected_status=expected_status, expected_error=expected_error,
        ))
    return specs


def warmup_specs(units: int) -> list[RequestSpec]:
    normal = build_specs("steady", count=4, duration=0, units=units, serial_start=900_000)
    refusal = build_specs(
        "early-refusals", count=1, duration=0, units=units, serial_start=901_000,
    )[0]
    return [*normal, RequestSpec(
        profile=refusal.profile, index=len(normal), api=refusal.api, stream=refusal.stream,
        offset=0, payload=refusal.payload, expected_marker=refusal.expected_marker,
        expected_status=refusal.expected_status, expected_error=refusal.expected_error,
    )]


def response_error_code(raw: str) -> str:
    # LiteLLM may put HTTP 422 in error.code. Accept only the exact public
    # guardrail message or its explicit stable code, never an arbitrary 422.
    if "pii_blocked" in raw or PII_BLOCKED_MESSAGE in raw:
        return "pii_blocked"
    try:
        payload = json.loads(raw)
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    value = error.get("code") if isinstance(error, dict) else None
    if value is None and isinstance(payload, dict):
        value = payload.get("code")
    return bounded_error_token(value)


def decode_success_body(raw: str, api: str, stream: bool) -> tuple[str, bool, bool]:
    """Return output, terminal status and whether any protocol frame was invalid."""
    if not stream:
        payload = json.loads(raw)
        output = extract_output_text(payload, api)
        terminal = isinstance(payload, dict) and not payload.get("error")
        if api == "responses":
            terminal = terminal and payload.get("status") == "completed"
        return output, terminal, False

    chunks: list[str] = []
    terminal = False
    protocol_error = False
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            if api == "chat":
                terminal = True
            continue
        try:
            event = json.loads(data)
        except ValueError:
            protocol_error = True
            continue
        if not isinstance(event, dict):
            protocol_error = True
            continue
        delta = stream_delta(event, api)
        if delta:
            chunks.append(delta)
        if event.get("type") == "response.completed":
            response = event.get("response")
            terminal = (
                isinstance(response, dict) and response.get("status") == "completed"
            )
            if not terminal:
                protocol_error = True
        if event.get("error") or event.get("type") in {
            "error", "response.failed", "response.incomplete",
        }:
            protocol_error = True
    return "".join(chunks), terminal, protocol_error


def refusal_matches(spec: RequestSpec, status: int, error_code: str) -> bool:
    return status == spec.expected_status and error_code == spec.expected_error


def execute_one(base_url: str, spec: RequestSpec, epoch: float, timeout: float) -> dict:
    started = None
    row = {
        "profile": spec.profile, "index": spec.index, "api": spec.api,
        "stream": spec.stream, "scheduled_offset_seconds": spec.offset,
        "expected_status": spec.expected_status, "outcome": "error",
    }
    try:
        time.sleep(max(0.0, epoch + spec.offset - time.monotonic()))
        started = time.monotonic()
        row["start_delay_ms"] = round(max(0.0, started - epoch - spec.offset) * 1000, 3)
        request = urllib.request.Request(
            base_url + ("/v1/responses" if spec.api == "responses" else "/v1/chat/completions"),
            data=json.dumps(spec.payload).encode(),
            headers={"Authorization": f"Bearer {MASTER_KEY}", "Content-Type": "application/json"},
            method="POST",
        )
        status = None
        try:
            with DIRECT_OPENER.open(request, timeout=timeout) as response:
                status = response.status
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as error:
            status = error.code
            raw = error.read().decode("utf-8", errors="replace")
        row["http_status"] = status
        output, terminal, protocol_error = "", False, False
        if status == 200:
            output, terminal, protocol_error = decode_success_body(raw, spec.api, spec.stream)
            row["protocol_error"] = protocol_error
        else:
            row["error_code"] = response_error_code(raw)

        if spec.expected_error:
            if refusal_matches(spec, status, row.get("error_code", "")):
                row["outcome"] = "expected_refusal"
            else:
                row["outcome"] = "unexpected_refusal_response"
        elif status == 200 and terminal and output == spec.expected_marker and not row.get("protocol_error"):
            row["outcome"] = "restored" if spec.stream else "success"
        elif status != 200:
            row["outcome"] = "unexpected_http_status"
        else:
            row["outcome"] = "restoration_or_protocol_mismatch"
            row["terminal_seen"] = terminal
    except (OSError, ValueError, http.client.HTTPException) as error:
        row["outcome"] = "transport_or_protocol_error"
        row["error_type"] = type(error).__name__
    finally:
        finished = time.monotonic()
        row["total_ms"] = round((finished - (started if started is not None else epoch)) * 1000, 3)
        row["completed_offset_seconds"] = round(finished - epoch, 6)
    return row


def summarize_workload(specs: list[RequestSpec], rows: list[dict], epoch: float) -> dict:
    expected = [row for row in rows if row["outcome"] in {"restored", "success", "expected_refusal"}]
    sse = [row for row in expected if row["stream"]]
    nonstream = [row for row in expected if not row["stream"]]
    latencies = [row["total_ms"] for row in expected]
    sse_latencies = [row["total_ms"] for row in sse]
    nonstream_latencies = [row["total_ms"] for row in nonstream]

    def percentiles(values: list[float]) -> dict:
        return {f"p{name}": percentile(values, quantile) for name, quantile in (
            (50, 0.50), (95, 0.95), (99, 0.99),
        )}

    elapsed = max((row["completed_offset_seconds"] for row in rows), default=time.monotonic() - epoch)
    status_counts: dict[str, int] = {}
    outcome_counts: dict[str, int] = {}
    operation_counts: dict[str, int] = {}
    for row in rows:
        operation = f"{row['api']}:{'stream' if row['stream'] else 'nonstream'}"
        operation_counts[operation] = operation_counts.get(operation, 0) + 1
        status = str(row.get("http_status", "transport_error"))
        status_counts[status] = status_counts.get(status, 0) + 1
        outcome = row["outcome"]
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
    return {
        "request_count": len(rows),
        "expected_outcome_count": len(expected),
        "failure_count": len(rows) - len(expected),
        "http_status_counts": dict(sorted(status_counts.items())),
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "operation_counts": dict(sorted(operation_counts.items())),
        "scheduled_duration_seconds": max((spec.offset for spec in specs), default=0.0),
        "elapsed_seconds": round(elapsed, 6),
        "completed_requests_per_second": round(len(rows) / elapsed, 6) if elapsed else None,
        "client_latency_ms": percentiles(latencies),
        "nonstream_latency_ms": percentiles(nonstream_latencies) if nonstream else None,
        "sse_completion_ms": percentiles(sse_latencies) if sse else None,
        "max_scheduled_start_delay_ms": round(max(
            (row.get("start_delay_ms", 0.0) for row in rows), default=0.0,
        ), 3),
        "max_allowed_start_delay_ms": MAX_SCHEDULED_START_DELAY_MS,
        "schedule_violation_count": sum(
            row.get("start_delay_ms", 0.0) > MAX_SCHEDULED_START_DELAY_MS for row in rows
        ),
        "arrival_model": "independent_scheduled_offsets",
    }


def execute_workload(
    base_url: str, specs: list[RequestSpec], *, timeout: float = 90, sequential: bool = False,
) -> tuple[dict, list[dict]]:
    if sequential:
        epoch = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as executor:
            futures = [executor.submit(execute_one, base_url, spec, epoch, timeout) for spec in specs]
            rows = [future.result() for future in futures]
    else:
        workers = len(specs)
        ready = threading.Barrier(workers + 1)
        release = threading.Event()
        epoch_box: list[float] = []

        def prepared_request(spec: RequestSpec) -> dict:
            ready.wait(timeout=60)
            if not release.wait(timeout=60):
                raise TimeoutError("load-generator start gate was not released")
            return execute_one(base_url, spec, epoch_box[0], timeout)

        # No request can finish or free its worker before every worker is
        # started. The scheduling epoch begins only after this barrier.
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [executor.submit(prepared_request, spec) for spec in specs]
            try:
                ready.wait(timeout=60)
            except threading.BrokenBarrierError:
                release.set()
                raise
            epoch = time.monotonic()
            epoch_box.append(epoch)
            release.set()
            rows = [future.result() for future in futures]
    rows.sort(key=lambda row: row["index"])
    return summarize_workload(specs, rows, epoch), rows


def psql(compose: list[str], database: str, sql: str, *, timeout: float = 30) -> str:
    return capture([
        *compose, "exec", "-T", "load-db", "psql", "-X", "-At",
        "-v", "ON_ERROR_STOP=1", "-U", "load", "-d", database, "-c", sql,
    ], timeout=timeout)


def statements_snapshot(compose: list[str]) -> list[dict]:
    # Run observer SQL in the postgres DB so it is not charged to LiteLLM's DB.
    raw = psql(compose, "postgres", """
SELECT COALESCE(json_agg(row_to_json(observed)), '[]'::json)::text FROM (
  SELECT s.queryid::text, s.calls, s.rows,
         round(s.total_exec_time::numeric, 6)::text AS total_exec_time_ms,
         s.query
  FROM pg_stat_statements AS s
  JOIN pg_database AS d ON d.oid = s.dbid
  WHERE d.datname = 'litellm'
) AS observed
""")
    return json.loads(raw) if raw else []


def is_card_update(statement: dict) -> bool:
    query = statement.get("query", "")
    # pg_stat_statements may parameterize even the guardrail_information string
    # literal on a long run. Identify the static reconciliation shape instead.
    return (
        re.search(r"\bUPDATE\s+(?:\"public\"\.)?\"LiteLLM_SpendLogs\"", query, re.IGNORECASE) is not None
        and "jsonb_set" in query
        and "jsonb_array_elements" in query
    )


def is_spend_observer(statement: dict) -> bool:
    query = re.sub(r"\s+", " ", statement.get("query", "")).strip()
    return bool(re.fullmatch(
        r"SELECT count\(\*\) FROM \"LiteLLM_SpendLogs\"", query, re.IGNORECASE,
    ))


def is_reset_observer(statement: dict) -> bool:
    query = re.sub(r"\s+", " ", statement.get("query", "")).strip()
    return query == "SELECT pg_stat_statements_reset()"


def aggregate_statements(statements: list[dict], request_count: int) -> dict:
    visible = [
        row for row in statements
        if not is_spend_observer(row) and not is_reset_observer(row)
    ]
    cards = [row for row in visible if is_card_update(row)]
    native = [row for row in visible if re.search(
        r"\bINSERT\s+INTO\s+(?:\"public\"\.)?\"LiteLLM_SpendLogs\"", row.get("query", ""), re.IGNORECASE,
    )]
    card_calls = sum(integer(row["calls"]) for row in cards)
    card_rows = sum(integer(row["rows"]) for row in cards)
    total_calls = sum(integer(row["calls"]) for row in visible)
    top = sorted(visible, key=lambda row: integer(row["calls"]), reverse=True)[:16]
    return {
        "sql_calls_total": total_calls,
        "sql_calls_per_request": ratio(total_calls, request_count),
        "native_spend_insert_calls": sum(integer(row["calls"]) for row in native),
        "native_spend_insert_rows": sum(integer(row["rows"]) for row in native),
        "card_update_calls": card_calls,
        "card_update_calls_per_request": ratio(card_calls, request_count),
        "card_update_rows": card_rows,
        "card_update_zero_row_attempts": max(card_calls - card_rows, 0),
        "observer_spend_count_calls_excluded": sum(
            integer(row["calls"]) for row in statements if is_spend_observer(row)
        ),
        "observer_reset_calls_excluded": sum(
            integer(row["calls"]) for row in statements if is_reset_observer(row)
        ),
        "statement_count": len(visible),
        "top_statements_by_calls": [{
            "calls": integer(row["calls"]), "rows": integer(row["rows"]),
            "total_exec_time_ms": float(row["total_exec_time_ms"]),
            "query": row["query"][:1000],
        } for row in top],
    }


def database_snapshot(compose: list[str]) -> dict:
    raw = psql(compose, "postgres", """
SELECT json_build_object(
  'wal_bytes', (SELECT wal_bytes::text FROM pg_stat_wal),
  'wal_records', (SELECT wal_records FROM pg_stat_wal),
  'wal_fpi', (SELECT wal_fpi FROM pg_stat_wal),
  'wal_lsn', pg_current_wal_lsn()::text,
  'tup_inserted', (SELECT tup_inserted FROM pg_stat_database WHERE datname = 'litellm'),
  'tup_updated', (SELECT tup_updated FROM pg_stat_database WHERE datname = 'litellm'),
  'tup_deleted', (SELECT tup_deleted FROM pg_stat_database WHERE datname = 'litellm'),
  'xact_commit', (SELECT xact_commit FROM pg_stat_database WHERE datname = 'litellm'),
  'xact_rollback', (SELECT xact_rollback FROM pg_stat_database WHERE datname = 'litellm'),
  'deadlocks', (SELECT deadlocks FROM pg_stat_database WHERE datname = 'litellm')
)::text
""")
    return json.loads(raw)


def spend_count(compose: list[str]) -> int:
    return int(psql(compose, "litellm", 'SELECT count(*) FROM "LiteLLM_SpendLogs"'))


def provider_request_count(compose: list[str]) -> int:
    container = capture([*compose, "ps", "-q", "load-mock-upstream-a"])
    raw = capture([
        "docker", "exec", container, "python", "-c",
        "import urllib.request; "
        "print(urllib.request.urlopen('http://127.0.0.1:8080/capture').read().decode())",
    ])
    return int(json.loads(raw)["provider_requests"])


def write_activity_snapshot(compose: list[str]) -> dict:
    # Observe spend-related DML for active-writer and reconciliation checks.
    # Empty schedulers may keep issuing housekeeping DML, so total write calls
    # are diagnostic rather than a quiet-period prerequisite.
    raw = psql(compose, "postgres", """
WITH writes AS (
  SELECT COALESCE(sum(s.calls), 0) AS calls
  FROM pg_stat_statements AS s
  JOIN pg_database AS d ON d.oid = s.dbid
  WHERE d.datname = 'litellm'
    AND (
      s.query ~* '^[[:space:]]*(INSERT|UPDATE|DELETE|MERGE)'
      OR (
        s.query ~* '^[[:space:]]*WITH'
        AND s.query ~* '(INSERT[[:space:]]+INTO|UPDATE[[:space:]]+|DELETE[[:space:]]+FROM|MERGE[[:space:]]+INTO)'
      )
    )
    AND (
      s.query ILIKE '%spend%'
      OR s.query ILIKE '%guardrail%'
      OR s.query ILIKE '%accounting%'
      OR s.query ILIKE '%gateway%'
      OR s.query ILIKE '%DailyRequestErrors%'
    )
), active AS (
  SELECT count(*) AS writers
  FROM pg_stat_activity AS a
  WHERE a.datname = 'litellm'
    AND a.state IN ('active', 'idle in transaction')
    AND (
      a.query ~* '^[[:space:]]*(INSERT|UPDATE|DELETE|MERGE)'
      OR a.query ~* '^[[:space:]]*WITH'
    )
    AND (
      a.query ILIKE '%spend%'
      OR a.query ILIKE '%guardrail%'
      OR a.query ILIKE '%accounting%'
      OR a.query ILIKE '%gateway%'
      OR a.query ILIKE '%DailyRequestErrors%'
    )
), cards AS (
  SELECT COALESCE(sum(s.calls), 0) AS calls
  FROM pg_stat_statements AS s
  JOIN pg_database AS d ON d.oid = s.dbid
  WHERE d.datname = 'litellm'
    AND s.query LIKE '%jsonb_set%'
    AND s.query LIKE '%jsonb_array_elements%'
    AND s.query ~* 'UPDATE[[:space:]]+("public"[.])?"LiteLLM_SpendLogs"'
)
SELECT json_build_object(
  'write_calls', (SELECT calls FROM writes),
  'active_writers', (SELECT writers FROM active),
  'card_update_calls', (SELECT calls FROM cards)
)::text
""")
    value = json.loads(raw)
    return {name: int(value[name]) for name in (
        "write_calls", "active_writers", "card_update_calls",
    )}


def wait_for_drain(compose: list[str], expected_rows: int, *, timeout: float = 120) -> float:
    started = time.monotonic()
    target_at = None
    card_stable_at = None
    previous_card_calls = None
    rows = 0
    activity = {"write_calls": 0, "active_writers": 0, "card_update_calls": 0}
    while time.monotonic() - started < timeout:
        rows = spend_count(compose)
        if rows > expected_rows:
            raise AssertionError(f"duplicate spend rows: expected {expected_rows}, found {rows}")
        activity = write_activity_snapshot(compose)
        now = time.monotonic()
        if activity["card_update_calls"] != previous_card_calls:
            previous_card_calls = activity["card_update_calls"]
            card_stable_at = now
        if rows == expected_rows and target_at is None:
            target_at = now
        if (
            target_at is not None and card_stable_at is not None
            # One complete bounded rollup interval must elapse after the last
            # native row. Empty schedulers may keep issuing housekeeping DML.
            and now - target_at >= SCHEDULER_FENCE_SECONDS
            and now - card_stable_at >= CARD_UPDATE_QUIET_SECONDS
            and activity["active_writers"] == 0
        ):
            return round(now - started, 6)
        time.sleep(0.5)
    raise TimeoutError(
        f"spend writer did not drain to {expected_rows} rows: rows={rows}, activity={activity}"
    )


def health_wait(base_url: str, timeout: float = 240) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with DIRECT_OPENER.open(base_url + "/health/liveliness", timeout=3) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.5)
    raise TimeoutError("LiteLLM did not become healthy")


def compose_for(project: str, override: Path) -> list[str]:
    return [
        "docker", "compose", "-p", project,
        "-f", str(BASE_COMPOSE), "-f", str(override),
    ]


def start_litellm(compose: list[str], env: dict, base_url: str) -> None:
    checked([
        *compose, "up", "-d", "--wait", "--no-deps", "load-litellm",
    ], timeout=240, env=env)
    health_wait(base_url)


def stop_litellm_and_wait(compose: list[str], env: dict, expected_rows: int) -> int:
    # Both 1.98 and 1.111 drain native spend logs on shutdown; 1.111 also
    # flushes spend counters. The bounded scheduler fence before this call
    # covers the older version's in-memory rollup queues.
    checked([
        *compose, "stop", "--timeout", "120", "load-litellm",
    ], timeout=150, env=env)
    container = capture([*compose, "ps", "-aq", "load-litellm"], env=env)
    exit_code = int(capture([
        "docker", "inspect", "--format", "{{.State.ExitCode}}", container,
    ]))
    if exit_code != 0:
        raise RuntimeError(f"LiteLLM did not exit gracefully: exit code {exit_code}")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        rows = spend_count(compose)
        activity = write_activity_snapshot(compose)
        if rows == expected_rows and activity["active_writers"] == 0:
            return exit_code
        time.sleep(0.2)
    raise TimeoutError("PostgreSQL writers remained active after LiteLLM shutdown")


def measure_profile(
    *, compose: list[str], base_url: str, db_container: str, profile: str,
    specs: list[RequestSpec], output_dir: Path, common_env: dict,
) -> dict:
    psql(compose, "litellm", "SELECT pg_stat_statements_reset()")
    before_db = database_snapshot(compose)
    before_count = spend_count(compose)
    before_provider = provider_request_count(compose)
    before_cpu = cpu_stat_sample(db_container)
    measurement_started = time.monotonic()
    with DockerStatsSampler(db_container) as sampler:
        workload, samples = execute_workload(base_url, specs)
        after_load_cpu = cpu_stat_sample(db_container)
        load_measurement_seconds = time.monotonic() - measurement_started
    # Drain observers are outside the CPU interval. SQL/WAL still include all
    # application writes through the fenced end of asynchronous processing.
    (output_dir / f"{profile}-samples.json").write_text(
        json.dumps(samples, indent=2) + "\n", encoding="utf-8",
    )
    if workload["failure_count"]:
        raise AssertionError(f"{profile} had unexpected outcomes: {workload['outcome_counts']}")
    if workload["schedule_violation_count"]:
        raise AssertionError(
            f"{profile} violated the open-loop schedule: "
            f"{workload['schedule_violation_count']} late starts"
        )
    after_provider = provider_request_count(compose)
    provider_delta = after_provider - before_provider
    expected_provider_calls = 0 if profile == "early-refusals" else len(specs)
    if provider_delta != expected_provider_calls:
        raise AssertionError(
            f"{profile} provider calls: expected {expected_provider_calls}, got {provider_delta}"
        )
    drain_seconds = wait_for_drain(compose, before_count + len(specs))
    shutdown_exit_code = stop_litellm_and_wait(
        compose, common_env, before_count + len(specs),
    )
    after_db = database_snapshot(compose)
    after_count = spend_count(compose)
    statements = statements_snapshot(compose)
    measurement_seconds = time.monotonic() - measurement_started
    if after_count != before_count + len(specs):
        raise AssertionError(f"unexpected spend rows after {profile}: {before_count} -> {after_count}")
    (output_dir / f"{profile}-statements.json").write_text(
        json.dumps(statements, indent=2) + "\n", encoding="utf-8",
    )
    sql = aggregate_statements(statements, len(specs))
    rows_written = sum(after_db[name] - before_db[name] for name in (
        "tup_inserted", "tup_updated", "tup_deleted",
    ))
    wal_lsn_bytes = parse_lsn(after_db["wal_lsn"]) - parse_lsn(before_db["wal_lsn"])
    wal_bytes = integer(after_db["wal_bytes"]) - integer(before_db["wal_bytes"])
    return {
        "profile": profile,
        "workload": workload,
        "provider_requests_before": before_provider,
        "provider_requests_after": after_provider,
        "provider_requests_delta": provider_delta,
        "drain_seconds": drain_seconds,
        "shutdown_exit_code": shutdown_exit_code,
        "load_measurement_seconds": round(load_measurement_seconds, 6),
        "measurement_seconds": round(measurement_seconds, 6),
        "spend_rows_before": before_count,
        "spend_rows_after": after_count,
        "spend_rows_inserted": after_count - before_count,
        "database_rows_written": rows_written,
        "database_rows_written_per_request": ratio(rows_written, len(specs)),
        "postgres_tup_inserted": after_db["tup_inserted"] - before_db["tup_inserted"],
        "postgres_tup_updated": after_db["tup_updated"] - before_db["tup_updated"],
        "postgres_tup_deleted": after_db["tup_deleted"] - before_db["tup_deleted"],
        "postgres_xact_commit": after_db["xact_commit"] - before_db["xact_commit"],
        "postgres_xact_rollback": after_db["xact_rollback"] - before_db["xact_rollback"],
        "postgres_deadlocks": after_db["deadlocks"] - before_db["deadlocks"],
        "wal_bytes": wal_bytes,
        "wal_bytes_per_request": ratio(wal_bytes, len(specs)),
        "wal_lsn_bytes": wal_lsn_bytes,
        "wal_records": after_db["wal_records"] - before_db["wal_records"],
        "wal_fpi": after_db["wal_fpi"] - before_db["wal_fpi"],
        "postgres_docker_stats": sampler.summary(),
        "postgres_cpu": cpu_interval(before_cpu, after_load_cpu, load_measurement_seconds),
        "sql": sql,
    }


def run_revision(
    revision: Revision, args: argparse.Namespace, output_dir: Path, common_env: dict,
) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    project = f"ru-pr148-{revision.label}-{os.getpid()}"
    override = output_dir / "compose.override.yml"
    source = revision.source
    assert source is not None
    override.write_text(f"""services:
  load-db:
    command:
      - postgres
      - -c
      - shared_preload_libraries=pg_stat_statements
      - -c
      - pg_stat_statements.track=all
      - -c
      - pg_stat_statements.track_utility=off
      - -c
      - pg_stat_statements.save=off
  load-mock-upstream-a:
    environment:
      MOCK_UNIQUE_CHAT_IDS: "true"
  load-litellm:
    image: {revision.image}
    build: null
    environment:
      PRESIDIO_ANALYZER_URL: http://load-mock-upstream-a:8080
      STORE_PROMPTS_IN_SPEND_LOGS: "false"
      PROXY_BATCH_WRITE_AT: "{PROXY_BATCH_WRITE_SECONDS}"
    volumes:
      - {source / 'litellm_guardrails'}:/app/litellm_guardrails:ro
      - {LOAD_CONFIG}:/app/config.yaml:ro
""", encoding="utf-8")
    compose = compose_for(project, override)
    base_url = ""
    try:
        checked([
            *compose, "up", "-d", "--wait", "--no-deps",
            "load-db", "load-redis", "load-mock-upstream-a", "load-litellm",
            "load-litellm-router",
        ], timeout=360, env=common_env)
        endpoint = capture([*compose, "port", "load-litellm-router", "4000"], env=common_env)
        base_url = "http://" + endpoint.replace("0.0.0.0", "127.0.0.1").replace("[::]", "127.0.0.1")
        health_wait(base_url)
        psql(compose, "litellm", "CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        psql(compose, "postgres", "CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        db_container = capture([*compose, "ps", "-q", "load-db"], env=common_env)
        if not db_container:
            raise AssertionError("load-db container not found")

        warmup, warmup_rows = execute_workload(
            base_url, warmup_specs(args.units), sequential=True,
        )
        (output_dir / "warmup.json").write_text(json.dumps({
            "summary": warmup, "samples": warmup_rows,
        }, indent=2) + "\n", encoding="utf-8")
        if warmup["failure_count"]:
            raise AssertionError(f"warmup failed: {warmup['outcome_counts']}")
        wait_for_drain(compose, len(warmup_rows))
        stop_litellm_and_wait(compose, common_env, len(warmup_rows))

        profile_results = []
        counts = {
            "steady": args.steady_requests,
            "responses-burst": args.burst_requests,
            "early-refusals": args.refusal_requests,
        }
        durations = {
            "steady": args.steady_seconds,
            "responses-burst": 0.0,
            "early-refusals": args.refusal_seconds,
        }
        for serial, profile in enumerate(PROFILES, start=1):
            start_litellm(compose, common_env, base_url)
            print(f"[{revision.label}] {profile}: {counts[profile]} requests", flush=True)
            specs = build_specs(
                profile, count=counts[profile], duration=durations[profile],
                units=args.units, serial_start=serial * 10_000,
            )
            result = measure_profile(
                compose=compose, base_url=base_url, db_container=db_container,
                profile=profile, specs=specs, output_dir=output_dir, common_env=common_env,
            )
            profile_results.append(result)
            print(
                f"[{revision.label}] {profile}: p95={result['workload']['client_latency_ms']['p95']} ms, "
                f"card UPDATE={result['sql']['card_update_calls']}, "
                f"SQL/request={result['sql']['sql_calls_per_request']}", flush=True,
            )
        return {
            "label": revision.label, "requested_revision": revision.requested,
            "sha": revision.sha, "image": revision.image, "image_id": revision.image_id,
            "profiles": profile_results,
        }
    except Exception as error:
        try:
            raw_rows = psql(compose, "litellm", """
SELECT COALESCE(json_agg(row_to_json(observed)), '[]'::json)::text FROM (
  SELECT status, model, "startTime", metadata->>'litellm_call_id' AS call_id
  FROM "LiteLLM_SpendLogs" ORDER BY "startTime"
) AS observed
""")
            debug = {
                "error_type": type(error).__name__, "error": str(error),
                "spend_rows": json.loads(raw_rows),
                "provider_requests": provider_request_count(compose),
            }
        except Exception as debug_error:
            debug = {
                "error_type": type(error).__name__, "error": str(error),
                "debug_error": type(debug_error).__name__,
            }
        (output_dir / "failure.json").write_text(
            json.dumps(debug, indent=2) + "\n", encoding="utf-8",
        )
        raise
    finally:
        cleanup = subprocess.run(
            [*compose, "down", "-v", "--remove-orphans"],
            check=False, capture_output=True, text=True, timeout=120, env=common_env,
        )
        if cleanup.returncode:
            (output_dir / "cleanup-failure.txt").write_text(
                cleanup.stdout + cleanup.stderr, encoding="utf-8",
            )
            raise RuntimeError(f"Compose cleanup failed for {project}: {cleanup.returncode}")
        remaining = capture([*compose, "ps", "-q"], env=common_env)
        if remaining:
            raise RuntimeError(f"Compose containers remain after cleanup for {project}")


def render_report(result: dict) -> str:
    lines = [
        "# Guardrail spend: сравнение трёх версий на одной нагрузке",
        "",
        "Открытая нагрузка; полные клиентские ответы и завершение SSE. Подробности и ограничения — в JSON.",
        "",
    ]
    for profile in PROFILES:
        lines.extend([
            f"## {profile}", "",
            "| Версия | SHA | Запросы | Ошибки | RPS | Client p95/p99, мс | SSE p95/p99, мс | SQL/запрос | Записано строк/запрос | Spend-строк | Card UPDATE (0-row) | WAL, MiB | DB CPU, ядер |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for run in result["runs"]:
            item = next(row for row in run["profiles"] if row["profile"] == profile)
            workload = item["workload"]

            def latency_pair(name: str) -> str:
                values = workload[name]
                return f"{values['p95']} / {values['p99']}" if values else "—"

            lines.append(
                f"| {run['label']} | `{run['sha'][:12]}` | {workload['request_count']} | "
                f"{workload['failure_count']} | {workload['completed_requests_per_second']} | "
                f"{latency_pair('client_latency_ms')} | {latency_pair('sse_completion_ms')} | "
                f"{item['sql']['sql_calls_per_request']} | {item['database_rows_written_per_request']} | "
                f"{item['spend_rows_inserted']} | {item['sql']['card_update_calls']} "
                f"({item['sql']['card_update_zero_row_attempts']}) | "
                f"{round(item['wal_lsn_bytes'] / 1024**2, 3)} | {item['postgres_cpu'].get('usage_cores')} |"
            )
        lines.append("")
    return "\n".join(lines)


def parse_revisions(values: list[str] | None) -> list[Revision]:
    revisions = []
    for value in values or DEFAULT_REVISIONS:
        label, separator, requested = value.partition("=")
        if not separator or SAFE_LABEL.fullmatch(label) is None or not requested:
            raise ValueError("revisions must use safe-label=git-revision")
        revisions.append(Revision(label=label, requested=requested))
    if len({item.label for item in revisions}) != len(revisions):
        raise ValueError("revision labels must be unique")
    return revisions


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-load", action="store_true", help="Confirm the bounded local load run")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--revision", action="append", help="label=git-revision; repeat for each version")
    parser.add_argument("--units", type=int, default=1000)
    parser.add_argument("--steady-requests", type=int, default=240)
    parser.add_argument("--steady-seconds", type=float, default=60.0)
    parser.add_argument("--burst-requests", type=int, default=128)
    parser.add_argument("--refusal-requests", type=int, default=240)
    parser.add_argument("--refusal-seconds", type=float, default=30.0)
    parser.add_argument("--skip-build", action="store_true", help="Reuse already tagged revision images")
    args = parser.parse_args()
    if not args.allow_load:
        parser.error("--allow-load is required")
    if not args.output_dir.is_absolute():
        parser.error("--output-dir must be absolute")
    if not 1 <= args.units <= 8000:
        parser.error("--units must be between 1 and 8000")
    for name in ("steady_requests", "burst_requests", "refusal_requests"):
        value = getattr(args, name)
        if not 1 <= value <= 256:
            parser.error(f"--{name.replace('_', '-')} must be between 1 and 256")
    for name in ("steady_seconds", "refusal_seconds"):
        value = getattr(args, name)
        if not math.isfinite(value) or not 0 <= value <= 600:
            parser.error(f"--{name.replace('_', '-')} must be between 0 and 600")
    total_units = args.units * (
        args.steady_requests + args.burst_requests + args.refusal_requests + 5
    )
    if total_units > 4_000_000:
        parser.error("bounded profile exceeds 4 million synthetic input units per revision")
    return args


def main() -> None:
    args = arguments()
    revisions = parse_revisions(args.revision)
    output = args.output_dir
    output.mkdir(parents=True, exist_ok=True)
    if (output / "comparison.json").exists():
        raise SystemExit("comparison.json already exists; choose a new output directory")
    work_root = output / "worktrees"
    work_root.mkdir()
    common_env = os.environ.copy()
    common_env.update({
        "LOAD_LITELLM_PORT": "0", "LOAD_ANALYZER_PORT": "0",
        "LOAD_DB_CPUS": "1.0", "LOAD_DB_MEMORY": "1g",
        "LOAD_REDIS_CPUS": "1.0", "LOAD_REDIS_MEMORY": "512m",
        "LOAD_MOCK_CPUS": "1.0", "LOAD_MOCK_MEMORY": "512m",
        "LOAD_LITELLM_CPUS": "2.0", "LOAD_LITELLM_MEMORY": "2g",
        "LOAD_ROUTER_CPUS": "1.0", "LOAD_ROUTER_MEMORY": "256m",
    })
    result = {
        "schema_version": 1,
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "parameters": {
            "units_per_request": args.units,
            "steady_requests": args.steady_requests,
            "steady_scheduled_seconds": args.steady_seconds,
            "responses_burst_requests": args.burst_requests,
            "responses_burst_scheduled_seconds": 0.0,
            "early_refusal_requests": args.refusal_requests,
            "early_refusal_scheduled_seconds": args.refusal_seconds,
            "postgres": "16-alpine, 1 CPU, 1 GiB, pg_stat_statements.track=all",
            "litellm_container": "2 CPU, 2 GiB",
            "mock_provider_analyzer": "1 CPU, 512 MiB, response delay 20 ms",
            "load_generator": "prestarted Python threads, ready barrier before epoch, one worker per request",
            "max_allowed_start_delay_ms": MAX_SCHEDULED_START_DELAY_MS,
            "proxy_batch_write_seconds": PROXY_BATCH_WRITE_SECONDS,
            "proxy_batch_write_max_jitter_seconds": PROXY_BATCH_WRITE_JITTER_SECONDS,
            "scheduler_fence_seconds": SCHEDULER_FENCE_SECONDS,
            "card_update_quiet_seconds": CARD_UPDATE_QUIET_SECONDS,
            "measurement": "after warmup; bounded scheduler DML fence; graceful LiteLLM shutdown flush before final SQL/WAL",
            "observer_exclusion": "observer statements use postgres DB; exact spend count SELECT is excluded",
            "raw_content_retained": False,
        },
        "harness": {
            "compose_sha256": sha256(BASE_COMPOSE),
            "config_sha256": sha256(LOAD_CONFIG),
            "mock_provider_sha256": sha256(MOCK_PROVIDER),
            "driver_sha256": sha256(Path(__file__).resolve()),
        },
        "docker": {
            "ncpu": int(capture(["docker", "info", "--format", "{{.NCPU}}"])),
            "memory_bytes": int(capture(["docker", "info", "--format", "{{.MemTotal}}"])),
            "architecture": capture(["docker", "info", "--format", "{{.Architecture}}"]),
            "operating_system": capture(["docker", "info", "--format", "{{.OperatingSystem}}"]),
        },
        "runs": [],
    }
    try:
        for revision in revisions:
            revision.sha = capture(["git", "rev-parse", f"{revision.requested}^{{commit}}"], timeout=30)
            revision.source = work_root / revision.label
            revision.image = f"ru-pr148-spend-load:{revision.label}-{revision.sha[:12]}"
            checked([
                "git", "worktree", "add", "--detach", str(revision.source), revision.sha,
            ], timeout=120)
            if not args.skip_build:
                print(f"[{revision.label}] building {revision.sha}", flush=True)
                checked([
                    "docker", "build", "-f", str(revision.source / "litellm" / "Dockerfile"),
                    "-t", revision.image, str(revision.source),
                ], timeout=1200)
            revision.image_id = capture(["docker", "image", "inspect", revision.image, "--format", "{{.Id}}"])
            result["runs"].append(run_revision(revision, args, output / revision.label, common_env))
            (output / "comparison.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
            )
    finally:
        for revision in revisions:
            if revision.source is not None and revision.source.exists():
                subprocess.run(
                    ["git", "worktree", "remove", str(revision.source)],
                    check=False, capture_output=True, timeout=60,
                )
    result["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    (output / "comparison.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    (output / "comparison.md").write_text(render_report(result), encoding="utf-8")
    print(f"Comparison reports: {output}", flush=True)


if __name__ == "__main__":
    main()
