"""Export logging health without touching the inference or writer threads."""

import atexit
import os
import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import Output


def register_metrics(handler: "Output") -> None:
    """Register once per handler, after the supervisor has set up worker env."""
    try:
        _register(handler)
    except (ImportError, OSError, ValueError, RuntimeError):
        # Optional dependency or unavailable mmap directory. Never log recursively.
        return


def _register(handler: "Output") -> None:
    from prometheus_client import REGISTRY, Counter, Gauge
    from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

    service = handler.encoder.service
    queue = handler.pending
    prefix = "ru_llm_logging_"
    if not os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        # A regular registry can sample directly without a background task.
        class LoggingCollector:
            def collect(self) -> Iterator[CounterMetricFamily | GaugeMetricFamily]:
                losses = CounterMetricFamily(
                    prefix + "dropped", "Log events lost.", labels=["service", "reason"]
                )
                for reason, value in handler.losses.items():
                    losses.add_metric([service, reason], value)
                yield losses
                for name, value in (("size", queue.qsize()), ("capacity", queue.maxsize)):
                    gauge = GaugeMetricFamily(
                        prefix + "queue_" + name, "Log queue " + name + ".", labels=["service"]
                    )
                    gauge.add_metric([service], value)
                    yield gauge

        REGISTRY.register(LoggingCollector())
        return

    # LiteLLM scrapes a separate MultiProcessCollector. Only native mmap
    # metrics are visible there; LiteLLM cleans up dead workers' live gauges.
    dropped = Counter(prefix + "dropped_total", "Log events lost.", ["service", "reason"])
    counters = {reason: dropped.labels(service, reason) for reason in handler.losses}
    previous = dict.fromkeys(counters, 0)
    size = Gauge(prefix + "queue_size", "Log queue size.", ["service"],
                 multiprocess_mode="livesum").labels(service)
    capacity = Gauge(prefix + "queue_capacity", "Log queue capacity.", ["service"],
                     multiprocess_mode="livesum").labels(service)
    capacity.set(queue.maxsize)
    stopping = threading.Event()

    def publish() -> None:
        while True:
            done = stopping.wait(0.25)
            try:
                for reason, counter in counters.items():
                    value = handler.losses[reason]
                    if value != previous[reason]:
                        counter.inc(value - previous[reason])
                        previous[reason] = value
                size.set(0 if done else queue.qsize())
                if done:
                    capacity.set(0)
            except (OSError, ValueError, RuntimeError):
                # Retry on the next sample without generating another log.
                if not done:
                    continue
            if done:
                return

    reporter = threading.Thread(target=publish, daemon=True, name="logging-metrics")
    reporter.start()

    @atexit.register
    def finish() -> None:
        handler.stop()
        stopping.set()
        reporter.join(timeout=1)
