"""Use the production transform on simulated post-CRI records, optionally index them."""
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4

from ru_llm_logging import Event, Settings, StructuredFormatter
from ru_llm_logging.contract import ACTIONS


def samples():
    for action in sorted(ACTIONS):
        service = "litellm"
        if action.startswith("presidio_"):
            service = "presidio-analyzer"
        elif action in {"analyzer_access", "triton_access", "http_access", "dmz_api_access", "dmz_admin_access"}:
            service = "nginx"
        elif action == "vendor_log":
            service = "triton"
        fields = {"request_id": str(uuid4())}
        if action == "env_assignment_masked":
            fields.update(name_count=3, value_count=4, policy_version="env54-v1", names=["PRIVATE"])
        if action.startswith("pii_guardrail_stream_"):
            fields.update(mapping_size=3, restored_fields=2)
        if action == "presidio_ner_startup_failed":
            fields.update(phase="triton_loading", failure_class="triton_load_failed",
                          startup_step="triton_config", startup_cause="triton_unavailable")
        record = logging.LogRecord("test", logging.INFO, "", 0, Event(action, fields), (), None)
        doc = json.loads(StructuredFormatter(service, Settings()).format(record))
        assert doc["event"]["action"] == action
        yield doc


def transform():
    event = {"request_id": str(uuid4()), "service": {"name": "litellm"}, "log": {"level": "INFO"},
             "event": {"action": "gateway_guardrail_audit", "duration": 123},
             "guardrail": {"status": "blocked"}, "message": "guardrail audit",
             "@timestamp": "2026-01-01T00:00:00Z", "schema_version": "1.0"}
    event["guardrail"].update(entity_counts={"PERSON": 2}, rules=["provider_key"])
    dirty = {**event, "message": "PRIVATE", "prompt": "PRIVATE",
             "service": {"name": "litellm", "token": "PRIVATE"},
             "guardrail": {**event["guardrail"], "input": "PRIVATE",
                           "entity_counts": {"PRIVATE": 3, "PERSON": 2},
                           "rules": ["PRIVATE", "provider_key", "provider_key"]},
              "gateway": {"stream": "PRIVATE"}, "http": {"response": {"status_code": "PRIVATE"}}}
    dirty["analyzer"] = {"startup_step": "PRIVATE", "startup_cause": "PRIVATE"}
    nginx = {**event, "request_id": "a" * 32, "service": {"name": "nginx"},
             "event": {"action": "analyzer_access"}, "nginx": {"field": "1000000", "upstream_status": "502, 200"},
             "http": {"request": {"method": "POST"}, "response": {"status_code": 200}}}
    messages = [json.dumps(dirty), json.dumps(nginx), '{"incomplete":"PRIVATE', "PRIVATE",
                json.dumps({**event, "schema_version": "2.0"}),
                json.dumps({**event, "event": {"action": "PRIVATE"}}),
                json.dumps({**event, "@timestamp": "PRIVATE"})]
    expected = {doc["request_id"]: doc for doc in samples()}
    messages.extend(map(json.dumps, expected.values()))
    invalid_id = str(uuid4())
    messages.append(json.dumps({**event, "request_id": invalid_id, "event": {"action": "env_assignment_masked"},
                                "guardrail": {"policy_version": "PRIVATE", "reason": "PRIVATE",
                                              "name_count": -1, "value_count": True}}))
    lines = [json.dumps({"message": msg, "kubernetes": {"pod_name": "test-pod", "labels": "PRIVATE"}})
             for msg in messages]
    result = subprocess.run([os.environ.get("VECTOR", "vector"), "-c", "tests/logging/vector-local.yaml",
                             "-c", "monitoring/vector-transform.yaml"], text=True, timeout=30,
                            input="\n".join(lines) + "\n", stdout=subprocess.PIPE, check=True)
    assert "PRIVATE" not in result.stdout
    rows = list(map(json.loads, result.stdout.splitlines()))
    assert len(rows) == len(lines) and all(row["kubernetes"]["pod"] == "test-pod" for row in rows)
    assert sum(row["event"]["action"] == "invalid_container_event" for row in rows) == 5
    access, = [row for row in rows if row.get("request_id") == nginx["request_id"]]
    assert access["http"] == nginx["http"] and access["nginx"] == nginx["nginx"]
    valid, = [row for row in rows if row.get("request_id") == event["request_id"]]
    assert valid["guardrail"] == event["guardrail"]
    assert valid["message"] == "gateway guardrail audit"
    assert "gateway" not in valid and "http" not in valid
    by_id = {row.get("request_id"): row for row in rows}
    assert "guardrail" not in by_id[invalid_id]
    verified = [valid]
    for uid, doc in expected.items():
        actual = by_id[uid]
        for field in ("service", "event", "guardrail", "analyzer"):
            assert actual.get(field) == doc.get(field), doc["event"]
        if doc["event"]["action"] in ("env_assignment_masked", "pii_guardrail_stream_restored",
                                      "pii_guardrail_stream_incomplete", "presidio_ner_startup_failed"):
            verified.append(actual)
    return verified


def elk(events):
    compose = ["docker", "compose", "-p", f"logging-{os.getpid()}", "-f", "tests/logging/elk.yml"]

    def ready(name, port, path):
        address = subprocess.check_output([*compose, "port", name, str(port)], text=True).strip()
        url = "http://" + address
        for _ in range(120):
            try:
                with urllib.request.urlopen(url + path, timeout=3):
                    return url
            except OSError:
                time.sleep(2)
        raise TimeoutError(name)

    try:
        subprocess.run([*compose, "up", "-d"], check=True)
        es = ready("elasticsearch", 9200, "/")
        ready("kibana", 5601, "/api/status")

        def send(path, payload, method="POST"):
            req = urllib.request.Request(es + path, json.dumps(payload).encode(),
                                         {"Content-Type": "application/json"}, method=method)
            with urllib.request.urlopen(req, timeout=15) as response:
                return json.load(response)

        send("/_index_template/ru-llm", json.loads(Path("monitoring/index-template.json").read_text()), "PUT")
        for event in events:
            send("/ru-llm-v1-test/_doc?refresh=true", event)
            hits = send("/ru-llm-v1-test/_search", {"query": {"term": {"request_id": event["request_id"]}}})
            assert hits["hits"]["total"]["value"] == 1
            assert hits["hits"]["hits"][0]["_source"] == event
        hits = send("/ru-llm-v1-test/_search", {"query": {"term": {"guardrail.policy_version": "env54-v1"}}})
        assert hits["hits"]["total"]["value"] == 1
        assert hits["hits"]["hits"][0]["_source"]["guardrail"] == {
            "name_count": 3, "value_count": 4, "policy_version": "env54-v1",
        }
        for key, value in (("phase", "triton_loading"), ("failure_class", "triton_load_failed"),
                           ("startup_step", "triton_config"), ("startup_cause", "triton_unavailable")):
            hits = send("/ru-llm-v1-test/_search", {"query": {"term": {"analyzer." + key: value}}})
            assert hits["hits"]["total"]["value"] == 1
    finally:
        subprocess.run([*compose, "down", "-v"], check=True)


if __name__ == "__main__":
    rows = transform()
    if "--elk" in sys.argv:
        elk(rows)
