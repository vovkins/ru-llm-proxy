"""Use the production transform on simulated post-CRI records, optionally index them."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4


def transform():
    event = {"request_id": str(uuid4()), "service": {"name": "litellm"}, "log": {"level": "INFO"},
             "event": {"action": "gateway_guardrail_audit", "duration": 123},
             "guardrail": {"status": "blocked"}, "message": "guardrail audit",
             "@timestamp": "2026-01-01T00:00:00Z", "schema_version": "1.0"}
    lines = [json.dumps({"message": msg, "kubernetes": {"pod_name": "test-pod"}})
             for msg in (json.dumps(event), '{"incomplete":"PRIVATE', "PRIVATE")]
    result = subprocess.run([os.environ.get("VECTOR", "vector"), "-c", "tests/logging/vector-local.yaml",
                             "-c", "monitoring/vector-transform.yaml"], text=True, timeout=30,
                            input="\n".join(lines) + "\n", stdout=subprocess.PIPE, check=True)
    assert "PRIVATE" not in result.stdout
    rows = list(map(json.loads, result.stdout.splitlines()))
    assert len(rows) == 3 and all(row["kubernetes"]["pod"] == "test-pod" for row in rows)
    assert sum(row["event"]["action"] == "invalid_container_event" for row in rows) == 2
    valid, = [row for row in rows if row.get("request_id") == event["request_id"]]
    assert valid["guardrail"] == event["guardrail"]
    return valid


def elk(event):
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
        send("/ru-llm-v1-test/_doc?refresh=true", event)
        hits = send("/ru-llm-v1-test/_search", {"query": {"term": {"request_id": event["request_id"]}}})
        assert hits["hits"]["total"]["value"] == 1
    finally:
        subprocess.run([*compose, "down", "-v"], check=True)


if __name__ == "__main__":
    row = transform()
    if "--elk" in sys.argv:
        elk(row)
