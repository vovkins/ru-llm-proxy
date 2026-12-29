"""Use real formatter output, not a hand-maintained imitation of the schema."""
import json
import logging
from pathlib import Path

import pytest

from ru_llm_logging import Event, StructuredFormatter
from ru_llm_logging.startup import STEPS, CAUSES, startup_event
from tests.e2e.topology_diagnostics import startup_events
from tests.e2e.upgrade_rollback_rehearsal import _extract_startup_failure_phase


@pytest.mark.parametrize("legacy", [False, True])
def test_startup_tools_read_both_schemas(legacy):
    fields = dict(phase="triton_loading", failure_class="triton_load_failed",
                  startup_step="triton_config", startup_cause="triton_unavailable",
                  exception="PRIVATE")
    lines = []
    for suffix in ("begin", "ready", "failed"):
        action = "presidio_ner_startup_" + suffix
        record = logging.LogRecord("test", logging.ERROR, "", 0, Event(action, fields), (), None)
        message = json.dumps({"event": action, **fields}) if legacy else StructuredFormatter(
            "presidio-analyzer").format(record)
        lines.append("2026-12-29T12:00:02Z " + message)
    result = startup_events(lines, "2026-12-29T12:00:01+00:00")
    assert len(result) == 3
    failed, = [row for row in result if row["event"].endswith("failed")]
    assert failed["startup_step"] == "triton_config"
    assert failed["startup_cause"] == "triton_unavailable"
    assert _extract_startup_failure_phase("\n".join(lines)) == ("triton_loading", "triton_load_failed")
    assert "PRIVATE" not in str(result)


def test_formatter_does_not_pass_arbitrary_startup_labels():
    fields = dict(startup_step="PRIVATE", startup_cause="PRIVATE")
    record = logging.LogRecord("test", logging.ERROR, "", 0,
                               Event("presidio_ner_startup_failed", fields), (), None)
    assert "PRIVATE" not in StructuredFormatter("presidio-analyzer").format(record)


def test_startup_enumerations_match_vector():
    source = Path("monitoring/vector-transform.yaml").read_text()
    branch = source.split('allowed = if key == "startup_step" {', 1)[1]
    decoder = json.JSONDecoder()
    steps, end = decoder.raw_decode(branch[branch.index("["):])
    remainder = branch[branch.index("[") + end:]
    causes, _ = decoder.raw_decode(remainder[remainder.index("["):])
    assert set(steps) == STEPS | {"unknown"}
    assert set(causes) == CAUSES | {"unknown"}


def test_mixed_versions_and_unknown_details_preserve_failure_identity():
    fields = dict(phase="triton_loading", failure_class="triton_load_failed",
                  startup_step=["PRIVATE"], startup_cause={"PRIVATE": "PRIVATE"})
    old = {"event": "presidio_ner_startup_failed", **fields}
    new = {"schema_version": "1.0", "event": {"action": old["event"]}, "analyzer": fields}
    assert startup_event(old) == startup_event(new) == {
        "event": old["event"], "phase": "triton_loading", "failure_class": "triton_load_failed",
        "startup_step": "unknown", "startup_cause": "unknown",
    }
    assert startup_event({**new, "schema_version": "999"}) is None
    for bad in (None, [], {"event": []}, {"event": {"action": []}}, {**new, "analyzer": []}):
        assert startup_event(bad) is None
