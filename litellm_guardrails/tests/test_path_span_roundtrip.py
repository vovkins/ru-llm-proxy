"""End-to-end proxy MASK and BLOCK roundtrip tests for confirmed-path vs unconfirmed span bounds."""

import json
from unittest.mock import AsyncMock

import litellm
import pytest

from litellm_guardrails.pii_guardrail import HTTPException, ProxyException, RuPIIGuardrail
from litellm_guardrails.tests.test_anthropic_restoration import AUTH, guard as make_guard, message


def _run_real_analyzer_with_fixed_ner(monkeypatch, source_text: str, input_kind: str, fragment: str, label: str):
    pytest.importorskip("presidio_analyzer")
    from presidio_analyzer import RecognizerResult
    from presidio import analyzer_server as server
    from presidio.ner.span_postprocessing import postprocess_spans
    from result_merging import DETECTION_SOURCE_METADATA_KEY, SOURCE_NER

    monkeypatch.setattr(server.ner_recognizer, "require_ready", lambda: None)
    monkeypatch.setattr(server.analyzer, "analyze", lambda **_: [])
    monkeypatch.setattr(server, "_analyze_document_base64", lambda _: [])
    monkeypatch.setattr(server.nlp_engine, "get_supported_languages", lambda: [])

    def fake_ner(text, **kwargs):
        if fragment not in text:
            return []
        start = text.index(fragment)
        ctx = kwargs.get("boundary_context")
        field_name = (
            ctx.field_name
            if ctx is not None and ctx.offset == 0 and len(text) == len(ctx.values.text)
            else None
        )
        repaired = postprocess_spans(
            text, [(start, start + len(fragment), label, 0.95)], "secrets-contracts",
            field_name=field_name,
        )
        return [
            RecognizerResult(
                entity_type=ent_label,
                start=ent_start,
                end=ent_end,
                score=ent_score,
                recognition_metadata={DETECTION_SOURCE_METADATA_KEY: SOURCE_NER},
            )
            for ent_start, ent_end, ent_label, ent_score in repaired
        ]

    monkeypatch.setattr(server.ner_recognizer, "analyze", fake_ner)
    response = server._analyze_sync(
        server.AnalyzeRequest(
            text=source_text,
            language="ru",
            score_threshold=0.35,
            input_kind=input_kind,
        )
    )
    return response.entities


@pytest.mark.asyncio
async def test_proxy_roundtrip_confirmed_workdir_preserves_safe_segments_and_restores_exact(monkeypatch):
    pytest.importorskip("presidio_analyzer")
    g = make_guard()
    g.dictionary_substitutions_enabled = False

    secret_seg = "87180033dc8e40ce866830b6271c144a"
    safe_prefix = "/Users/dev/.local/share/jobs/cases/61967/"
    full_path = safe_prefix + secret_seg
    fragment = "40ce866830b6271c144a"

    async def analyze_via_server(text):
        return _run_real_analyzer_with_fixed_ner(
            monkeypatch, text, "json_arguments", fragment, "SECRET_KEY",
        )

    g._analyze_text = AsyncMock(side_effect=analyze_via_server)
    tool_block = {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"workdir": full_path}}
    request = {"messages": [{"role": "assistant", "content": [tool_block]}]}

    await g.async_pre_call_hook(AUTH, None, request, "anthropic_messages")
    # Safe path segments stay intact; secret segment is masked completely.
    assert tool_block["input"]["workdir"] == f"{safe_prefix}<SECRET_KEY_1>"
    assert secret_seg not in json.dumps(tool_block)

    # Provider echoes masked path -> proxy restores exact original workdir.
    reply = message("Running in " + tool_block["input"]["workdir"], {"workdir": tool_block["input"]["workdir"]})
    await g.async_post_call_success_hook(request, AUTH, reply)
    assert reply["content"][0]["text"] == f"Running in {full_path}"
    assert reply["content"][1]["input"] == {"workdir": full_path}


@pytest.mark.asyncio
async def test_proxy_roundtrip_unconfirmed_base64_masks_full_value_and_blocks_in_block_mode(monkeypatch):
    pytest.importorskip("presidio_analyzer")
    full_value = "alpha/bravo/charly/delta"
    fragment = "bravo"

    async def analyze_via_server(text):
        return _run_real_analyzer_with_fixed_ner(
            monkeypatch, text, "json_arguments", fragment, "AUTH_TOKEN",
        )

    # 1) MASK mode: full unconfirmed value covered on egress + exact restore.
    g_mask = make_guard()
    g_mask.dictionary_substitutions_enabled = False
    g_mask._analyze_text = AsyncMock(side_effect=analyze_via_server)
    tool_block = {"type": "tool_use", "id": "call_2", "name": "Send", "input": {"value": full_value}}
    request = {"messages": [{"role": "assistant", "content": [tool_block]}]}

    await g_mask.async_pre_call_hook(AUTH, None, request, "anthropic_messages")
    assert tool_block["input"]["value"] == "<AUTH_TOKEN_1>"
    for part in ("alpha", "bravo", "charly", "delta"):
        assert part not in json.dumps(tool_block)

    reply = message("Token: <AUTH_TOKEN_1>", {"value": "<AUTH_TOKEN_1>"})
    await g_mask.async_post_call_success_hook(request, AUTH, reply)
    assert reply["content"][0]["text"] == f"Token: {full_value}"
    assert reply["content"][1]["input"] == {"value": full_value}

    # 2) BLOCK mode: refused before provider for both confirmed path and unconfirmed value.
    for payload in (
        {"workdir": "/Users/dev/cases/61967/87180033dc8e40ce866830b6271c144a"},
        {"value": full_value},
    ):
        g_block = make_guard()
        g_block.pii_mode = "block"
        g_block.dictionary_substitutions_enabled = False
        if "workdir" in payload:
            g_block._analyze_text = AsyncMock(
                side_effect=lambda t: _run_real_analyzer_with_fixed_ner(
                    monkeypatch, t, "json_arguments", "40ce866830b6271c144a", "SECRET_KEY"
                )
            )
        else:
            g_block._analyze_text = AsyncMock(side_effect=analyze_via_server)
        req_block = {
            "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "c", "name": "T", "input": payload}]}
            ]
        }
        with pytest.raises((HTTPException, ProxyException, litellm.UnprocessableEntityError)) as caught:
            await g_block.async_pre_call_hook(AUTH, None, req_block, "anthropic_messages")
        assert getattr(caught.value, "status_code", None) == 422
