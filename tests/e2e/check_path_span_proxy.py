"""Mandatory end-to-end HTTP MASK/BLOCK checks for path-span boundary rules.

Runs against real LiteLLM mask/block proxies, real Presidio Analyzer (with
inference fixed only at the Triton layer), Redis, and mock-upstream provider.
Any missing fixture or service component fails hard (never skipped).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import urllib.error

from dkb_corpus_checks import capture, payload_for, reset
from ner_instruction_checks import _request, _restored_text
from ner_protocol_checks import native_json_result

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures/path-span-roundtrip.json"


PII_BLOCKED_MESSAGE = "Request contains personal data and was blocked by PII policy."


def _is_pii_blocked_error(payload: object) -> bool:
    """Return True only for a structured pii_blocked error or LiteLLM's HTTP 422 wrapper."""
    if isinstance(payload, dict):
        if payload.get("code") == "pii_blocked":
            return True
        error = payload.get("error")
        if (
            isinstance(error, dict)
            and str(error.get("code", "")) == "422"
            and PII_BLOCKED_MESSAGE in str(error.get("message", ""))
        ):
            return True
        return any(_is_pii_blocked_error(value) for value in payload.values())
    if isinstance(payload, list):
        return any(_is_pii_blocked_error(item) for item in payload)
    return False


def _extract_provider_user_content(wire_payload: dict, api: str) -> str:
    """Extract the actual user content string sent to the provider."""
    if api == "chat/completions":
        content = wire_payload["messages"][0]["content"]
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        raise AssertionError(f"Unexpected chat message content shape: {wire_payload!r}")
    raw_input = wire_payload["input"]
    if isinstance(raw_input, str):
        return raw_input
    if isinstance(raw_input, list) and raw_input:
        first = raw_input[0]
        if isinstance(first, dict):
            content = first.get("content")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                return "".join(
                    part.get("text", "")
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
    raise AssertionError(f"Unexpected responses input shape: {wire_payload!r}")


def _assert_block_422(
    blocked_url: str,
    endpoint: str,
    payload: dict,
    capture_url: str,
    forbidden: tuple[str, ...],
) -> None:
    reset(capture_url)
    try:
        _request(blocked_url, endpoint, payload, stream=bool(payload.get("stream")))
    except urllib.error.HTTPError as exc:
        assert exc.code == 422, (endpoint, exc.code)
        raw_error = exc.read().decode("utf-8", errors="replace")
        try:
            parsed_error = json.loads(raw_error)
        except json.JSONDecodeError as err:
            raise AssertionError((endpoint, "422 response is not JSON", raw_error)) from err
        assert _is_pii_blocked_error(parsed_error), (
            endpoint,
            "422 error body must indicate pii_blocked (structured code or LiteLLM PII block message)",
            parsed_error,
        )
        for secret in forbidden:
            assert secret not in raw_error, (endpoint, secret, raw_error)
    else:
        raise AssertionError((endpoint, "Sensitive path-span case was not blocked with 422"))
    state = capture(capture_url)
    assert state["provider_requests"] == 0, (endpoint, state)
    assert state["provider_captured_texts"] == [], (endpoint, state)


def check(proxy_url: str, blocked_url: str, capture_url: str, fixture_path: Path = FIXTURE_PATH) -> dict[str, int]:
    if not fixture_path.is_file():
        raise FileNotFoundError(f"Required path-span fixture is missing: {fixture_path}")
    cases = json.loads(fixture_path.read_text(encoding="utf-8"))
    if not cases:
        raise ValueError(f"Path-span fixture is empty: {fixture_path}")

    counts = {
        "text_mask": 0,
        "text_block": 0,
        "json_args_mask": 0,
        "json_args_block": 0,
        "clean_block_control": 0,
    }

    clean_message = "Обычное контрольное сообщение без секретов и путей."
    for api in ("chat/completions", "responses"):
        for stream in (False, True):
            clean_payload = {
                "model": "mock-chat" if api == "chat/completions" else "mock-responses",
                "stream": stream,
            }
            clean_payload.update(
                {"messages": [{"role": "user", "content": clean_message}]}
                if api == "chat/completions"
                else {"input": clean_message}
            )
            reset(capture_url)
            clean_body = _request(blocked_url, "/v1/" + api, clean_payload, stream=stream)
            clean_state = capture(capture_url)
            assert clean_state["provider_requests"] == 1, ("clean_block_control", api, stream, clean_state)
            assert not clean_state["provider_saw_pii_placeholder"], (
                "clean_block_control", api, stream, clean_state
            )
            assert _restored_text(clean_body, api, stream) == clean_message, (
                "clean_block_control", api, stream, clean_body
            )
            counts["clean_block_control"] += 1

    for case in cases:
        case_id = case["id"]
        source = case["source"]
        fragment = case["fragment"]
        label = case["label"]
        placeholder = f"<{label}_1>"
        expected_text = case["expected_text"]
        text_only = bool(case.get("text_only", False))
        expected_json_args = case.get("expected_json_arguments")
        narrowed = bool(case["narrowed"])
        safe_segments = tuple(case["safe_segments_preserved"])
        narrowed_json = bool(case.get("narrowed_json_arguments", narrowed))
        safe_segments_json = tuple(case.get("safe_segments_preserved_json_arguments", safe_segments))
        expected_masked_text = source.replace(expected_text, placeholder, 1)
        expected_obj = None if text_only else json.loads(source)
        expected_masked_json_obj = (
            None
            if text_only
            else json.loads(source.replace(expected_json_args, placeholder, 1))
        )

        # 1. Plain text messages across chat/completions and responses (non-stream & stream).
        for api in ("chat/completions", "responses"):
            for stream in (False, True):
                payload = {
                    "model": "mock-chat" if api == "chat/completions" else "mock-responses",
                    "stream": stream,
                }
                payload.update(
                    {"messages": [{"role": "user", "content": source}]}
                    if api == "chat/completions"
                    else {"input": source}
                )
                reset(capture_url)
                body = _request(proxy_url, "/v1/" + api, payload, stream=stream)
                state = capture(capture_url)
                assert state["provider_requests"] == 1, (case_id, api, stream, state)
                assert state["provider_saw_pii_placeholder"], (case_id, api, stream, state)
                assert not state["provider_saw_canary"], (case_id, api, stream, state)
                assert len(state["provider_captured_texts"]) == 1, (case_id, api, stream, state)
                wire = state["provider_captured_texts"][0]
                wire_payload = json.loads(wire)
                sent_text = _extract_provider_user_content(wire_payload, api)
                assert sent_text == expected_masked_text, (
                    case_id, api, stream, "provider text mismatch", sent_text, expected_masked_text
                )
                assert expected_text not in wire, (case_id, api, stream, "secret leaked to provider", wire)
                assert fragment not in wire, (case_id, api, stream, "fragment leaked to provider", wire)
                if narrowed:
                    for segment in safe_segments:
                        assert segment in sent_text, (
                            case_id, api, stream, "safe segment lost", segment, sent_text
                        )
                restored = _restored_text(body, api, stream)
                assert restored == source, (case_id, api, stream, restored, source)
                counts["text_mask"] += 1

                _assert_block_422(
                    blocked_url,
                    "/v1/" + api,
                    payload,
                    capture_url,
                    forbidden=(expected_text, fragment),
                )
                counts["text_block"] += 1

        if text_only:
            continue

        # 2. JSON tool-call arguments (input_kind="json_arguments") across chat/completions and responses.
        for api in ("chat/completions", "responses"):
            for stream in (False, True):
                behavior = "JSON_NUMBER_ECHO E9_FRAGMENTED_RESPONSE NATIVE_ARGUMENT_TOOL"
                payload = payload_for(behavior, api, stream, True)
                payload["metadata"] = {"test_behavior": behavior}
                target = (
                    payload["messages"][1]["tool_calls"][0]["function"]
                    if api == "chat/completions"
                    else payload["input"][1]
                )
                target["arguments"] = source
                properties = {
                    key: (
                        {"type": "object"}
                        if isinstance(val, dict)
                        else {"type": "array"}
                        if isinstance(val, list)
                        else {"type": "string"}
                    )
                    for key, val in expected_obj.items()
                    if fragment not in key
                }
                parameters: dict[str, object] = {"type": "object"}
                if properties:
                    parameters["properties"] = properties
                if len(properties) < len(expected_obj):
                    parameters["additionalProperties"] = True
                function = {
                    "name": "inspect",
                    "parameters": parameters,
                }
                payload["tools"] = (
                    [{"type": "function", "function": function}]
                    if api == "chat/completions"
                    else [{"type": "function", **function}]
                )
                reset(capture_url)
                body = _request(proxy_url, "/v1/" + api, payload, stream=stream)
                state = capture(capture_url)
                assert state["provider_requests"] == 1, (case_id, api, stream, state)
                assert state["provider_saw_pii_placeholder"], (case_id, api, stream, state)
                assert not state["provider_saw_canary"], (case_id, api, stream, state)
                captured_args = state["provider_native_arguments"]
                assert len(captured_args) == 1, (case_id, api, stream, state)
                outgoing_args = captured_args[0]
                outgoing_args_obj = json.loads(outgoing_args)
                assert outgoing_args_obj == expected_masked_json_obj, (
                    case_id, api, stream, "provider JSON arguments mismatch",
                    outgoing_args_obj, expected_masked_json_obj
                )
                assert expected_json_args not in outgoing_args, (
                    case_id, api, stream, "secret leaked in JSON arguments", outgoing_args
                )
                assert fragment not in outgoing_args, (
                    case_id, api, stream, "fragment leaked in JSON arguments", outgoing_args
                )
                if narrowed_json:
                    decoded_blob = json.dumps(outgoing_args_obj, ensure_ascii=False)
                    for segment in safe_segments_json:
                        assert segment in decoded_blob, (
                            case_id, api, stream, "safe segment lost in JSON arguments",
                            segment, outgoing_args_obj, outgoing_args,
                        )
                restored_args = native_json_result(body, api, stream, True)
                assert json.loads(restored_args) == expected_obj, (
                    case_id, api, stream, restored_args, expected_obj
                )
                counts["json_args_mask"] += 1

                _assert_block_422(
                    blocked_url,
                    "/v1/" + api,
                    payload,
                    capture_url,
                    forbidden=(expected_json_args, fragment),
                )
                counts["json_args_block"] += 1

    print(json.dumps({"status": "passed", "path_span_proxy_checks": counts}))
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy-url", required=True)
    parser.add_argument("--block-proxy-url", required=True)
    parser.add_argument("--capture-url", required=True)
    args = parser.parse_args()
    check(args.proxy_url, args.block_proxy_url, args.capture_url)
