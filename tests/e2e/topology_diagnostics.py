"""Bounded projections of private Docker logs for the topology report."""

from datetime import datetime, timezone
import json
import re


# Loaded only in the disposable production topology. Never log a URI, body,
# client identifier, request header or raw upstream response.
ROUTE_CONFIG = """
map $uri $gate_route {
    default 0;
    /v1/chat/completions chat;
    /v1/responses responses;
    /health/liveliness live;
    /v2/models/tiny2/versions/1/ready ready;
    /v2/models/tiny2/versions/1/config config;
    /v2/models/tiny2/versions/1/infer infer;
}
log_format gate_route 'GATE $request_id $gate_route $status|$upstream_addr|$upstream_status|'
                      '$upstream_connect_time|$upstream_header_time|$upstream_response_time';
access_log /dev/stdout gate_route if=$gate_route;
add_header X-Topology-Request-Id $request_id always;
"""

STARTUP_FAILURES = {
    ("artifact_verification", "artifact_invalid"),
    ("model_validation", "manifest_contract_invalid"),
    ("triton_loading", "triton_load_failed"),
    ("startup", "startup_failed"),
}
STEPS = frozenset(("artifact", "manifest", "imports", "tokenizer", "local_config",
                   "triton_client", "triton_ready", "triton_config", "triton_contract",
                   "runtime_contract", "warmup"))
CAUSES = frozenset(("configuration", "io_error", "invalid_value", "dependency_import_failed",
                    "triton_overloaded", "triton_contract_invalid", "triton_unavailable",
                    "not_ready", "analysis_deadline_exceeded", "unexpected_failure",
                    "triton_inference_failed", "forward_pass_failed", "tokenizer_failed",
                    "triton_load_failed", "warmup_failed"))
REQUEST_ID = re.compile("[a-f0-9]{32}")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z")


def timestamp(value):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value) or value.startswith("0001-"):
        return None
    try:
        seconds, _, fraction = value[:-1].partition(".")
        dt = datetime.fromisoformat(seconds).replace(
            microsecond=int(fraction[:6].ljust(6, "0")), tzinfo=timezone.utc)
        return dt.isoformat()
    except ValueError:
        return None


def startup_events(lines, started_at):
    """Only structured lifecycle events from this container's latest start."""
    events = []
    if not started_at:
        return events
    for line in lines:
        raw_time, _, message = line.partition(" ")
        when = timestamp(raw_time)
        if not when or when < started_at or len(message) > 4096 or "presidio_ner_startup_" not in message:
            continue
        try:
            parsed = json.loads(message[message.index("{"):])
        except (ValueError, RecursionError):
            continue
        if not isinstance(parsed, dict):
            continue
        event = parsed.get("event")
        if event not in ("presidio_ner_startup_begin", "presidio_ner_startup_failed", "presidio_ner_startup_ready"):
            continue
        row = {"utc": when, "event": event}
        if event == "presidio_ner_startup_failed":
            pair = (parsed.get("phase"), parsed.get("failure_class"))
            if all(isinstance(x, str) for x in pair) and pair in STARTUP_FAILURES:
                row.update(phase=pair[0], failure_class=pair[1])
            for key, allowed in (("startup_step", STEPS), ("startup_cause", CAUSES)):
                val = parsed.get(key)
                row[key] = val if isinstance(val, str) and val in allowed else "unknown"
        events.append(row)
    return sorted(events, key=lambda item: item["utc"])[-3:]


def peers(containers):
    return {network["IPAddress"]: row["Id"] for row in containers
            if row["Config"]["Labels"].get("com.docker.compose.service") in ("litellm", "ner-triton")
            and row["State"].get("Running")
            for network in row["NetworkSettings"]["Networks"].values() if network.get("IPAddress")}


def route_events(lines, before, current):
    """Preserve each attempt, even if the final status is 200."""
    events = []
    for line in lines:
        if " GATE " not in line or len(line) > 2048:
            continue
        head, *columns = line.split("|")
        match = re.fullmatch(r"(\S+) GATE ([0-9a-f]{32}) (chat|responses|live|ready|config|infer) ([1-5]\d\d)", head)
        if not match or len(columns) != 5:
            continue
        when, request_id, route, status = match.groups()
        when = timestamp(when)
        fields = [column.split(", ") for column in columns]
        if not when or not 1 <= len(fields[0]) <= 4 or len({len(field) for field in fields}) != 1:
            continue
        attempts = []
        for peer, code, connect, header, response in zip(*fields):
            address = peer.rpartition(":")[0]
            if address in current:
                role = "reused" if address in before and before[address] != current[address] else "current"
            else:
                role = "removed" if address in before else "unknown"
            attempts.append({
                "peer": role,
                "status": int(code) if re.fullmatch(r"[1-5]\d\d", code) else None,
                **{name: float(value) if re.fullmatch(r"\d{1,5}\.\d{3}", value) else None
                   for name, value in (("connect_s", connect), ("header_s", header), ("response_s", response))},
            })
        events.append({"utc": when, "request_id": request_id, "route": route,
                       "status": int(status), "attempts": attempts})
    return events[-32:]
