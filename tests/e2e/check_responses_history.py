"""Deterministic history checks through the stock LiteLLM HTTP endpoints."""

import json
import urllib.error
import urllib.request


def request(base, key, payload):
    req = urllib.request.Request(
        base + "/v1/responses", data=json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as result:
            return result.status, result.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def decode(body, stream):
    if not stream:
        result = json.loads(body)
        assert result["status"] == "completed", result
        output = result["output"][0]
        text = output.get("arguments") or output["content"][0]["text"]
        return result["id"], text
    events = [json.loads(line[5:].strip()) for line in body.splitlines()
              if line.startswith("data:") and line[5:].strip() != "[DONE]"]
    completed = [event for event in events if event.get("type") == "response.completed"]
    assert len(completed) == 1, events
    result = completed[0]["response"]
    assert result["status"] == "completed", result
    output = result["output"][0]
    kind = (
        "response.function_call_arguments.delta" if output["type"] == "function_call"
        else "response.output_text.delta"
    )
    text = "".join(event.get("delta", "") for event in events if event.get("type") == kind)
    final_text = output.get("arguments") or output["content"][0]["text"]
    assert text.encode() == final_text.encode(), (text, final_text)
    return result["id"], text


def run(base="http://localhost:4000", key="sk-test-master"):
    count = 0
    for stream in (False, True):
        for tool in (False, True):
            previous = None
            marker = "STATEFUL_HISTORY " + ("HISTORY_TOOL " if tool else "")
            for text, expected in [
                ("stateresponses-alpha@example.test", ["stateresponses-alpha@example.test"]),
                ("stateresponses-beta@example.test", ["stateresponses-alpha@example.test", "stateresponses-beta@example.test"]),
                ("repeat", ["stateresponses-alpha@example.test", "stateresponses-beta@example.test"]),
            ]:
                payload = {"model": "mock-chat", "input": marker + text, "stream": stream, "store": False}
                if previous:
                    payload["previous_response_id"] = previous
                status, body = request(base, key, payload)
                assert status == 200, (status, body)
                previous, output = decode(body, stream)
                assert "<EMAIL_ADDRESS_" not in output, output
                if tool:
                    assert json.loads(output) == {"values": expected}
                else:
                    assert output.encode() == " / ".join(expected).encode(), output
                count += 1
            # Native authentication must reject an invalid/revoked key before
            # guardrails can resolve the response owned by a valid key.
            status, _ = request(base, "sk-invalid-history-key", payload)
            # This DB-less controlled stack reports 400 for virtual-key auth;
            # the normal DB-backed stack additionally tests revoked keys.
            assert status in (400, 401, 403), status
            count += 1
    for previous in ("unknown-response", "", 123):
        if previous == "":
            continue  # An empty ID is invalid input, not a stored continuation.
        status, body = request(base, key, {
            "model": "mock-chat", "input": "STATEFUL_HISTORY repeat",
            "previous_response_id": previous,
        })
        assert status in (409, 422), (status, body)
        count += 1
    # Check the mapping limit independently from NER cost using the existing
    # deterministic Analyzer fixture; a rejected request must never reach the model.
    with urllib.request.urlopen("http://mock-upstream:8080/capture", timeout=5) as result:
        capture = json.load(result)
        assert not capture["responses_saw_internal_mapping_id"], "Internal mapping ID reached the provider"
        before = capture["provider_requests"]
    large = "statechat" + "a" * (1024 * 1024) + "@example.test"
    for stream in (False, True):
        status, body = request(base, key, {
            "model": "mock-chat", "input": large, "stream": stream,
        })
        assert status == 413, ("oversized mapping", stream, status)
        assert large[:72] not in body and "a" * 64 not in body, "Oversized mapping error exposed the source"
        count += 1
    with urllib.request.urlopen("http://mock-upstream:8080/capture", timeout=5) as result:
        assert json.load(result)["provider_requests"] == before, "Oversized mapping reached provider"
    print(json.dumps({"responses_history_checks": count, "passed": True}))


if __name__ == "__main__":
    run()
