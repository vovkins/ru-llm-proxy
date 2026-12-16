"""Reproducible CPU and output-volume sample; no provider or personal data."""
import logging
import time
from uuid import uuid4

from ru_llm_logging import Event, StructuredFormatter


def main(count=10000):
    formatter = StructuredFormatter("litellm")
    total = 0
    started = time.process_time_ns()
    for _ in range(count):
        uid = str(uuid4())
        for action, fields in (
            ("gateway_guardrail_request_shape", {"message_count": 1, "stream": True}),
            ("gateway_guardrail_audit", {"status": "masked", "entity_counts": {"PERSON": 1},
                                         "guardrail_mode": "pre_call", "latency_ms": 5.5}),
            ("gateway_request_completed", {"method": "POST", "status_code": 200, "stream": True,
                                           "outcome": "success", "duration_ms": 125.1}),
        ):
            record = logging.LogRecord("probe", logging.INFO, "", 0,
                                       Event(action, {**fields, "request_id": uid}), (), None)
            total += len(formatter.format(record).encode()) + 1
    elapsed = time.process_time_ns() - started
    print(f"{count} requests, {count * 3} events, {total / count:.1f} bytes/request, "
          f"{elapsed / count / 1000:.1f} CPU us/request")


if __name__ == "__main__":
    main()
