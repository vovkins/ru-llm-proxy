"""Lightweight contracts for the 400-user Locust profile."""

from __future__ import annotations

import json
from argparse import Namespace
from collections import Counter
import stat
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "load"))

import load_support  # noqa: E402
import guardrail_spend_compare  # noqa: E402
import cache_contract_probe  # noqa: E402
import manage_keys  # noqa: E402
import resilience_checks  # noqa: E402
import sample_metrics  # noqa: E402
import stateful_checks  # noqa: E402
import summarize_run  # noqa: E402


def _whitespace_units(value: object) -> int:
    if isinstance(value, str):
        return len(value.split())
    if isinstance(value, list):
        return sum(_whitespace_units(item) for item in value)
    if isinstance(value, dict):
        if isinstance(value.get("text"), str):
            return len(value["text"].split())
        if isinstance(value.get("content"), str):
            return len(value["content"].split())
        return sum(
            _whitespace_units(item)
            for item in value.values()
            if isinstance(item, (list, dict))
        )
    return 0


def test_cache_probe_compares_stored_fields_without_requiring_source_text():
    stored = {"start": 0, "end": 4, "entity_type": "PERSON", "score": 0.9}
    raw = dict(stored, text="private-value")
    reference = json.dumps({"entities": [stored]})
    assert cache_contract_probe.matches_serialized_entities(reference, [stored])
    assert not cache_contract_probe.matches_serialized_entities(reference, [raw])


@pytest.mark.parametrize("field,value", [
    ("start", 1), ("end", 5), ("entity_type", "PASSWORD"), ("score", 0.8),
])
def test_cache_probe_never_ignores_coordinate_class_or_score_changes(field, value):
    stored = {"start": 0, "end": 4, "entity_type": "PERSON", "score": 0.9}
    reference = json.dumps({"entities": [stored]})
    assert not cache_contract_probe.matches_serialized_entities(reference, [dict(stored, **{field: value})])


@pytest.mark.parametrize("reference", [None, "invalid", "null", "[]", "{}", '{"entities":null}'])
def test_cache_probe_missing_reference_is_not_reported_as_equality(reference):
    assert not cache_contract_probe.matches_serialized_entities(reference, [])


def test_cache_probe_supports_empty_results_without_accepting_extra_fields():
    assert cache_contract_probe.matches_serialized_entities('{"entities":[]}', [])
    assert not cache_contract_probe.matches_serialized_entities(
        '{"entities":[{"text":"private-value"}]}', [{"text": "private-value"}])


@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("restored", [False, True])
def test_protocol_success_requires_restored_value(monkeypatch, api, stream, restored):
    monkeypatch.setattr(
        stateful_checks,
        "http_request",
        lambda *args, **kwargs: stateful_checks.HTTPResult(200, {}, b""),
    )
    monkeypatch.setattr(
        stateful_checks,
        "response_text",
        lambda *args: "synthetic-city" if restored else "<LOCATION_1>",
    )
    kwargs = {
        "base_url": "http://mock.invalid",
        "master_key": "synthetic-key",
        "api": api,
        "stream": stream,
        "marker": "synthetic-city",
        "expect_success": True,
    }
    if restored:
        assert stateful_checks.run_protocol_case(**kwargs)["validation_result"] == "restored"
    else:
        with pytest.raises(AssertionError, match="success path failed"):
            stateful_checks.run_protocol_case(**kwargs)


def test_context_sizes_are_bounded_unique_and_ordered():
    assert load_support.parse_context_sizes("1000,8000,50000,1000000") == (
        1_000,
        8_000,
        50_000,
        1_000_000,
    )
    for invalid in ("", "8000,1000", "1000,1000", "0", "1000001"):
        with pytest.raises(ValueError):
            load_support.parse_context_sizes(invalid)


def test_large_context_guard_requires_an_explicit_concurrency_override():
    with pytest.raises(ValueError, match="LOAD_ALLOW_LARGE_CONCURRENT"):
        load_support.validate_large_context_safety(
            (1_000, 256_000), 400, allow_large_concurrent=False
        )

    load_support.validate_large_context_safety(
        (1_000, 1_000_000), 400, allow_large_concurrent=True
    )


def test_full_history_grows_to_requested_context_size_for_both_apis():
    for api in ("chat", "responses"):
        conversation = load_support.ConversationState(
            user_index=7,
            api=api,
            context_mode="full-history",
            stream=False,
            sizes=(10, 25, 50),
            model="mock-chat",
        )
        requests = [conversation.next_request() for _ in range(3)]

        request_field = "messages" if api == "chat" else "input"
        assert [
            _whitespace_units(request.payload[request_field]) for request in requests
        ] == [10, 25, 50]
        assert all(request.expected_marker in json.dumps(request.payload) for request in requests)


def test_unique_input_variation_bypasses_full_text_cache_without_changing_size():
    conversation = load_support.ConversationState(
        user_index=7,
        api="chat",
        context_mode="one-shot",
        stream=False,
        sizes=(100,),
        model="mock-chat",
        input_variation="unique",
    )

    first = conversation.next_request()
    second = conversation.next_request()

    assert first.payload != second.payload
    assert _whitespace_units(first.payload["messages"]) == 100
    assert _whitespace_units(second.payload["messages"]) == 100
    assert first.expected_marker == second.expected_marker


def test_repeat_input_variation_preserves_warm_cache_workload():
    conversation = load_support.ConversationState(
        user_index=7,
        api="responses",
        context_mode="one-shot",
        stream=False,
        sizes=(10,),
        model="mock-chat",
    )

    assert conversation.next_request().payload == conversation.next_request().payload


def test_previous_response_profile_sends_only_delta_and_preserves_response_id():
    conversation = load_support.ConversationState(
        user_index=3,
        api="responses",
        context_mode="previous-response",
        stream=True,
        sizes=(10, 25),
        model="mock-chat",
    )

    first = conversation.next_request()
    conversation.update_response_id("resp-safe-identifier")
    second = conversation.next_request()

    assert "previous_response_id" not in first.payload
    assert second.payload["previous_response_id"] == "resp-safe-identifier"
    assert _whitespace_units(second.payload["input"]) == 15


def test_encrypted_state_is_forwarded_as_opaque_non_user_content():
    conversation = load_support.ConversationState(
        user_index=2,
        api="responses",
        context_mode="encrypted-state",
        stream=False,
        sizes=(10, 20),
        model="mock-chat",
    )
    conversation.next_request()
    conversation.update_response_id("resp-safe")
    request = conversation.next_request()

    reasoning = request.payload["input"][0]
    assert reasoning == {
        "type": "reasoning",
        "id": "reasoning-2-1",
        "encrypted_content": "opaque-provider-state-not-user-content",
        "summary": [],
    }


def test_key_pool_assigns_disjoint_deterministic_shards(tmp_path):
    key_file = tmp_path / "keys.json"
    key_file.write_text(
        json.dumps({"keys": [f"sk-test-{index}" for index in range(8)]}),
        encoding="utf-8",
    )

    first = load_support.KeyPool(key_file, shard_index=0, shard_count=2)
    second = load_support.KeyPool(key_file, shard_index=1, shard_count=2)
    first_values = {first.acquire()[1] for _ in range(4)}
    second_values = {second.acquire()[1] for _ in range(4)}

    assert first_values.isdisjoint(second_values)
    assert first_values | second_values == {f"sk-test-{index}" for index in range(8)}


def test_safe_report_drops_request_response_and_secret_values(tmp_path):
    writer = load_support.SafeReportWriter(
        tmp_path,
        node="test",
        metadata={"profile": "smoke", "model": "mock-chat"},
    )
    writer.record(
        {
            "timestamp": 1,
            "api": "responses",
            "context_mode": "full-history",
            "stream": "false",
            "context_tokens": 1_000,
            "status_code": 200,
            "total_ms": 12.5,
            "ttft_ms": "",
            "validation_result": "restored",
            "error_kind": "",
            "error_code": "",
            "error_type": "",
            "retry_after_seconds": "",
            "request": "private-user@example.test",
            "response": "private response",
            "key": "sk-must-not-appear",
        }
    )
    summary = writer.close()
    serialized = "\n".join(path.read_text() for path in tmp_path.iterdir())

    assert summary["success_count"] == 1
    assert summary["successful_requests_per_second"] > 0
    assert summary["failure_rate"] == 0
    assert summary["error_kind_counts"] == {}
    assert summary["error_code_counts"] == {}
    assert summary["error_type_counts"] == {}
    assert summary["retry_after_seconds_counts"] == {}
    assert summary["validation_counts"] == {"restored": 1}
    assert summary["synthetic_input_units_per_second"] > 0
    assert "private-user" not in serialized
    assert "private response" not in serialized
    assert "sk-must-not-appear" not in serialized


def test_safe_report_rejects_path_traversal_in_node_name(tmp_path):
    with pytest.raises(ValueError, match="safe filename"):
        load_support.SafeReportWriter(
            tmp_path,
            node="../outside",
            metadata={"profile": "smoke"},
        )


def test_safe_report_aggregates_only_bounded_error_metadata(tmp_path):
    writer = load_support.SafeReportWriter(
        tmp_path,
        node="errors",
        metadata={"profile": "steady"},
    )
    writer.record(
        {
            "timestamp": 1,
            "status_code": 503,
            "total_ms": 10,
            "error_kind": "http_503",
            "error_code": "analyzer_overloaded",
            "error_type": "service_unavailable",
            "retry_after_seconds": "2",
        }
    )

    summary = writer.close()

    assert summary["error_kind_counts"] == {"http_503": 1}
    assert summary["error_code_counts"] == {"analyzer_overloaded": 1}
    assert summary["error_type_counts"] == {"service_unavailable": 1}
    assert summary["retry_after_seconds_counts"] == {"2": 1}


def test_safe_report_summarizes_affinity_without_keys_or_markers(tmp_path):
    writer = load_support.SafeReportWriter(
        tmp_path,
        node="affinity",
        metadata={"profile": "steady"},
    )
    for user_index, deployments in (
        (0, ("load-mock-a", "load-mock-a")),
        (1, ("load-mock-b", "load-mock-a")),
    ):
        for deployment_id in deployments:
            writer.record(
                {
                    "timestamp": 1,
                    "user_index": user_index,
                    "status_code": 200,
                    "total_ms": 10,
                    "deployment_id": deployment_id,
                }
            )

    summary = writer.close()

    assert summary["initial_deployment_counts"] == {
        "load-mock-a": 1,
        "load-mock-b": 1,
    }
    assert summary["deployment_transition_count"] == 1


def test_provider_capture_summary_drops_repeated_paths_and_unknown_fields():
    summary = stateful_checks.safe_provider_capture(
        {
            "deployment_id": "load-mock-a",
            "provider_requests": 3,
            "provider_request_paths": [
                "/v1/chat/completions",
                "/v1/chat/completions",
                "/v1/responses",
            ],
            "provider_saw_pii_placeholder": True,
            "provider_saw_synthetic_marker": False,
            "request_body": "private-user@example.test",
        }
    )

    assert summary == {
        "deployment_id": "load-mock-a",
        "provider_requests": 3,
        "provider_request_path_counts": {
            "/v1/chat/completions": 2,
            "/v1/responses": 1,
        },
        "provider_saw_pii_placeholder": True,
        "provider_saw_synthetic_marker": False,
    }


def test_admin_churn_checks_key_without_calling_a_model(monkeypatch):
    calls = []
    model_checks = 0

    def fake_request(_base_url, path, **kwargs):
        nonlocal model_checks
        calls.append((path, kwargs.get("payload")))
        if path == "/key/generate":
            return stateful_checks.HTTPResult(200, {}, b'{"key":"sk-temporary"}')
        if path == "/models":
            model_checks += 1
            status = 200 if model_checks == 1 else 403
            return stateful_checks.HTTPResult(status, {}, b"{}")
        return stateful_checks.HTTPResult(200, {}, b"{}")

    moments = iter((0.0, 0.0, 0.0, 6.0))
    monkeypatch.setattr(stateful_checks, "http_request", fake_request)
    monkeypatch.setattr(stateful_checks.time, "monotonic", lambda: next(moments))
    args = Namespace(
        base_url="http://proxy.invalid",
        master_key="sk-master",
        revocation_timeout_seconds=5,
        revocation_required_denials=1,
        revocation_poll_seconds=0,
        churn_interval_seconds=0,
    )
    counters = Counter()

    stateful_checks.churn_worker(args, deadline=5, counters=counters)

    assert counters == {
        "created": 1,
        "read": 1,
        "used": 1,
        "deleted": 1,
        "revoked": 1,
    }
    assert [payload for path, payload in calls if path == "/models"] == [None, None]
    assert not any(path.startswith("/v1/") for path, _payload in calls)


def test_resilience_fault_windows_include_recovery_grace():
    events = [
        {"fault_started_at": 100, "recovered_at": 110},
        {"fault_started_at": 200, "recovered_at": 215},
    ]

    assert resilience_checks.fault_windows(events, 5) == [
        (99, 115),
        (199, 220),
    ]
    assert resilience_checks.timestamp_in_windows(114, [(99, 115)])
    assert not resilience_checks.timestamp_in_windows(116, [(99, 115)])


def test_resilience_waits_for_every_users_success(tmp_path):
    sample_path = tmp_path / "samples-local.csv"
    sample_path.write_text(
        "timestamp,user_index,error_kind\n"
        "100,0,http_503\n"
        "101,0,\n"
        "102,1,\n",
        encoding="utf-8",
    )

    result = resilience_checks.wait_for_user_successes(
        tmp_path,
        expected_users=2,
        since=101,
        timeout=1,
    )

    assert result["successful_user_count"] == 2
    assert result["completed_at"] > 0


def test_resilience_user_recovery_timeout_is_bounded(tmp_path):
    with pytest.raises(TimeoutError, match="recovered=0/2"):
        resilience_checks.wait_for_user_successes(
            tmp_path,
            expected_users=2,
            since=None,
            timeout=0,
        )


def test_resilience_shortens_only_request_mapping_ttls(monkeypatch):
    commands = []
    monkeypatch.setattr(
        resilience_checks,
        "service_container_ids",
        lambda _compose_file, _service: ["redis-container"],
    )
    monkeypatch.setattr(
        resilience_checks,
        "run_command",
        lambda command, **_kwargs: commands.append(command) or "1",
    )

    resilience_checks.shorten_mapping_ttls(Path("compose.yml"), 15)

    command = commands[0]
    assert command[:4] == ["docker", "exec", "redis-container", "redis-cli"]
    assert "pii_mapping:*" in command[-3]
    assert "pii_analysis_cache" not in command[-3]
    assert command[-1] == "15000"


def test_resilience_accepts_and_cleans_bounded_mappings_after_redis_outage(
    monkeypatch,
):
    observed = {
        "pii_mappings": {
            "count": 5,
            "min_ttl_ms": 6_000_000,
            "max_ttl_ms": 6_100_000,
            "invalid_ttl_count": 0,
        },
        "analysis_cache_entries": {"invalid_ttl_count": 0},
        "deployment_affinity": {"invalid_ttl_count": 0},
    }
    final = {
        **observed,
        "pii_mappings": {
            "count": 0,
            "min_ttl_ms": None,
            "max_ttl_ms": None,
            "invalid_ttl_count": 0,
        },
    }
    shortened = []
    monkeypatch.setattr(resilience_checks, "redis_snapshot", lambda _path: observed)
    monkeypatch.setattr(
        resilience_checks,
        "shorten_mapping_ttls",
        lambda _path, ttl: shortened.append(ttl),
    )
    monkeypatch.setattr(
        resilience_checks,
        "wait_for_no_mappings",
        lambda _path, timeout: final,
    )

    result, report, failures = resilience_checks.finalize_mapping_state(
        Path("compose.yml"),
        mapping_ttl_seconds=7_200,
        cleanup_ttl_seconds=15,
        cleanup_grace_seconds=10,
        allow_ttl_bounded_residual=True,
    )

    assert result["pii_mappings"]["count"] == 0
    assert report["accepted_after_redis_outage"] is True
    assert report["observed"]["count"] == 5
    assert report["test_ttl_shortened"] is True
    assert shortened == [15]
    assert failures == []


def test_resilience_rejects_unexplained_residual_mappings(monkeypatch):
    observed = {
        "pii_mappings": {
            "count": 1,
            "min_ttl_ms": 6_000_000,
            "max_ttl_ms": 6_000_000,
            "invalid_ttl_count": 0,
        }
    }
    final = {
        "pii_mappings": {
            "count": 0,
            "min_ttl_ms": None,
            "max_ttl_ms": None,
            "invalid_ttl_count": 0,
        }
    }
    monkeypatch.setattr(resilience_checks, "redis_snapshot", lambda _path: observed)
    monkeypatch.setattr(resilience_checks, "shorten_mapping_ttls", lambda *_args: None)
    monkeypatch.setattr(
        resilience_checks,
        "wait_for_no_mappings",
        lambda _path, timeout: final,
    )

    _result, report, failures = resilience_checks.finalize_mapping_state(
        Path("compose.yml"),
        mapping_ttl_seconds=7_200,
        cleanup_ttl_seconds=15,
        cleanup_grace_seconds=10,
        allow_ttl_bounded_residual=False,
    )

    assert report["accepted_after_redis_outage"] is False
    assert failures == ["unexplained_or_unbounded_residual_mappings"]


def test_resilience_measures_application_recovery_for_every_fault():
    events = [
        {"scenario": "analyzer", "fault_started_at": 100, "recovered_at": 110},
        {"scenario": "redis", "fault_started_at": 200, "recovered_at": 210},
    ]
    samples = [
        {"timestamp": "111", "user_index": "0", "error_kind": ""},
        {"timestamp": "115", "user_index": "1", "error_kind": ""},
        {"timestamp": "211", "user_index": "0", "error_kind": ""},
        {"timestamp": "230", "user_index": "1", "error_kind": ""},
    ]

    assert resilience_checks.application_recovery(events, samples, 2, 5) == [
        {
            "scenario": "analyzer",
            "component_recovered_at": 110,
            "application_recovered_at": 115,
            "application_recovery_seconds": 5,
            "recovered_user_count": 2,
            "expected_user_count": 2,
            "fault_window": [99, 120],
        },
        {
            "scenario": "redis",
            "component_recovered_at": 210,
            "application_recovered_at": 230,
            "application_recovery_seconds": 20,
            "recovered_user_count": 2,
            "expected_user_count": 2,
            "fault_window": [199, 235],
        },
    ]


def test_resilience_reports_incomplete_recovery_before_next_fault():
    recovery = resilience_checks.application_recovery(
        [
            {"scenario": "redis", "fault_started_at": 100, "recovered_at": 110},
            {"scenario": "postgres", "fault_started_at": 200, "recovered_at": 210},
        ],
        [{"timestamp": "115", "user_index": "0", "error_kind": ""}],
        expected_users=2,
        grace_seconds=5,
    )

    assert recovery[0]["application_recovered_at"] is None
    assert recovery[0]["recovered_user_count"] == 1
    assert recovery[0]["fault_window"] == [99, 199]
    assert resilience_checks.scenario_for_timestamp(150, recovery) == "redis"
    assert resilience_checks.scenario_for_timestamp(205, recovery) == "postgres"


def test_resilience_affinity_allows_transitions_only_after_redis_fault():
    samples = [
        {
            "timestamp": "10",
            "user_index": "0",
            "deployment_id": "load-mock-a",
            "error_kind": "",
        },
        {
            "timestamp": "20",
            "user_index": "0",
            "deployment_id": "load-mock-b",
            "error_kind": "",
        },
        {
            "timestamp": "30",
            "user_index": "1",
            "deployment_id": "load-mock-a",
            "error_kind": "",
        },
        {
            "timestamp": "50",
            "user_index": "1",
            "deployment_id": "load-mock-b",
            "error_kind": "",
        },
    ]

    assert resilience_checks.affinity_transitions(samples, 40) == {
        "after_redis_fault": 1,
        "before_redis_fault": 1,
    }


def test_resilience_selects_one_replica_and_requires_redundancy(monkeypatch):
    monkeypatch.setattr(
        resilience_checks,
        "service_container_ids",
        lambda _compose_file, service: (
            ["container-a", "container-b"]
            if service == "load-litellm"
            else ["container-a"]
        ),
    )

    assert resilience_checks.select_fault_target(
        Path("compose.yml"), "litellm"
    ) == ("container-b", 2)
    with pytest.raises(RuntimeError, match="requires at least 2"):
        resilience_checks.select_fault_target(Path("compose.yml"), "analyzer")


def test_resilience_admin_probe_uses_only_key_administration(monkeypatch):
    calls = []

    def fake_request(_base_url, path, **kwargs):
        calls.append((path, kwargs.get("payload")))
        return stateful_checks.HTTPResult(200, {}, b'{"key":"sk-probe"}')

    monkeypatch.setattr(resilience_checks, "http_request", fake_request)

    result = resilience_checks.admin_round_trip(
        "http://proxy.invalid",
        "sk-master",
    )

    assert result == {"create_status": 200, "delete_status": 200}
    assert [path for path, _payload in calls] == ["/key/generate", "/key/delete"]
    assert not any(path.startswith("/v1/") for path, _payload in calls)


def test_key_state_is_atomic_and_owner_only(tmp_path):
    path = tmp_path / "keys.json"
    manage_keys.write_state(path, {"schema_version": 1, "keys": ["sk-test"]})

    assert manage_keys.read_state(path)["keys"] == ["sk-test"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".keys-*"))


def test_local_calibration_keys_are_bounded_and_do_not_call_litellm(
    tmp_path, monkeypatch
):
    key_file = tmp_path / "keys.json"
    monkeypatch.setattr(
        manage_keys,
        "request_json",
        lambda *_args, **_kwargs: pytest.fail("LiteLLM must not be called"),
    )
    args = Namespace(key_file=key_file, count=3, model="mock-chat")

    manage_keys.create_local_keys(args)

    state = manage_keys.read_state(key_file)
    assert len(state["keys"]) == 3
    assert all(key.startswith("sk-load-local-") for key in state["keys"])


def test_key_cleanup_persists_only_the_not_yet_deleted_batches(tmp_path, monkeypatch):
    path = tmp_path / "keys.json"
    keys = [f"sk-test-{index}" for index in range(75)]
    manage_keys.write_state(path, {"schema_version": 1, "keys": keys})
    calls = []

    def fail_second_batch(_base_url, _path, **kwargs):
        calls.append(kwargs["payload"]["keys"])
        if len(calls) == 2:
            raise RuntimeError("bounded test failure")
        return {}

    monkeypatch.setattr(manage_keys, "request_json", fail_second_batch)
    args = Namespace(
        key_file=path,
        base_url="http://litellm.invalid",
        master_key="sk-test-master",
    )

    with pytest.raises(RuntimeError, match="bounded test failure"):
        manage_keys.delete_keys(args)

    assert manage_keys.read_state(path)["keys"] == keys[50:]
    assert calls == [keys[:50], keys[50:]]


def test_resource_summary_aggregates_replicas_per_timestamp():
    samples = [
        {
            "timestamp": 1,
            "service": "load-presidio-analyzer",
            "container_id": "first",
            "cpu_percent": 80.0,
            "memory_used_bytes": 100,
            "pids": 5,
        },
        {
            "timestamp": 1,
            "service": "load-presidio-analyzer",
            "container_id": "second",
            "cpu_percent": 90.0,
            "memory_used_bytes": 120,
            "pids": 6,
        },
        {
            "timestamp": 2,
            "service": "load-presidio-analyzer",
            "container_id": "first",
            "cpu_percent": 40.0,
            "memory_used_bytes": 110,
            "pids": 5,
        },
    ]

    summary = summarize_run.resource_summary(samples)["load-presidio-analyzer"]

    assert summary == {
        "replicas_seen": 2,
        "peak_total_cpu_percent": 170.0,
        "peak_total_memory_bytes": 220,
        "peak_single_replica_memory_bytes": 120,
        "peak_pids_per_replica": 6,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    (("1KiB", 1024), ("1.5MiB", 1572864), ("2GB", 2_000_000_000)),
)
def test_metric_sampler_parses_docker_byte_units(value, expected):
    assert sample_metrics.parse_bytes(value) == expected


def test_metric_sampler_tolerates_transient_docker_placeholders():
    assert sample_metrics.integer("--") == 0
    assert sample_metrics.percentage("--") == 0.0


def test_cgroup_cpu_parser_keeps_only_numeric_allowlisted_fields():
    parsed = sample_metrics.parse_cpu_stats(
        "usage_usec 1000000\nnr_periods 10\nnr_throttled 2\nthrottled_usec 500000\n"
        "secret private-value\nusage_usec not-a-number\n", "200000 100000")
    assert parsed == {"usage_usec": 1_000_000, "nr_periods": 10, "nr_throttled": 2,
                      "throttled_usec": 500_000, "quota_cores": 2}
    assert "private-value" not in json.dumps(parsed)
    assert sample_metrics.parse_cpu_stats("", "") == {}
    assert sample_metrics.parse_cpu_stats("", "max 100000") == {"quota_cores": None}


def test_cpu_interval_measures_throttling_without_equating_it_to_host_load():
    before = {"usage_usec": 1_000_000, "nr_periods": 10, "nr_throttled": 2,
              "throttled_usec": 0, "quota_cores": 2}
    after = {"usage_usec": 3_000_000, "nr_periods": 20, "nr_throttled": 5,
             "throttled_usec": 200_000, "quota_cores": 2}
    assert sample_metrics.cpu_interval(before, after, 2) == {
        "available": True, "usage_cores": 1, "throttled_seconds": .2,
        "throttled_period_fraction": .3, "quota_cores": 2}
    assert sample_metrics.cpu_interval(after, before, 2) == {"available": False, "counter_reset": True}
    assert sample_metrics.cpu_interval({}, {}, 2) == {"available": False}
    for seconds in (0, -1, float("nan"), float("inf")):
        assert sample_metrics.cpu_interval(before, after, seconds) == {"available": False}
    changed = sample_metrics.cpu_interval(before, dict(after, quota_cores=1), 2)
    assert changed["quota_changed"] and changed["quota_cores"] is None


def test_guardrail_spend_specs_are_deterministic_and_select_expected_guardrail():
    first = guardrail_spend_compare.build_specs(
        "steady", count=4, duration=6, units=20, serial_start=10_000,
    )
    second = guardrail_spend_compare.build_specs(
        "steady", count=4, duration=6, units=20, serial_start=10_000,
    )

    assert first == second
    assert [spec.api for spec in first] == ["chat", "responses", "chat", "responses"]
    assert [spec.stream for spec in first] == [False, False, True, True]
    assert [spec.offset for spec in first] == [0, 2, 4, 6]
    assert all(spec.payload["guardrails"] == ["load-mask"] for spec in first)

    refusal = guardrail_spend_compare.build_specs(
        "early-refusals", count=1, duration=0, units=20,
    )[0]
    assert refusal.payload["guardrails"] == ["load-block"]
    assert refusal.expected_status == 422
    assert refusal.expected_error == "pii_blocked"


def test_guardrail_spend_sql_accounting_counts_zero_row_card_updates():
    statements = [
        {
            "queryid": "1", "calls": 7, "rows": 2, "total_exec_time_ms": "12.5",
            "query": 'UPDATE "public"."LiteLLM_SpendLogs" SET metadata = jsonb_set('
                     'metadata, $1, $2) WHERE request_id IN ($3, $4) '
                     'AND EXISTS (SELECT 1 FROM jsonb_array_elements($5) AS incoming)',
        },
        {
            "queryid": "2", "calls": 2, "rows": 20, "total_exec_time_ms": "8",
            "query": 'INSERT INTO "public"."LiteLLM_SpendLogs" (request_id) SELECT $1',
        },
        {
            "queryid": "3", "calls": 4, "rows": 4, "total_exec_time_ms": "2",
            "query": 'SELECT token FROM "LiteLLM_VerificationToken" WHERE token = $1',
        },
        {
            "queryid": "4", "calls": 9, "rows": 9, "total_exec_time_ms": "3",
            "query": 'SELECT count(*) FROM "LiteLLM_SpendLogs"',
        },
        {
            "queryid": "5", "calls": 1, "rows": 1, "total_exec_time_ms": "0.1",
            "query": "SELECT pg_stat_statements_reset()",
        },
    ]

    result = guardrail_spend_compare.aggregate_statements(statements, request_count=10)

    assert result["sql_calls_total"] == 13
    assert result["sql_calls_per_request"] == 1.3
    assert result["native_spend_insert_calls"] == 2
    assert result["native_spend_insert_rows"] == 20
    assert result["card_update_calls"] == 7
    assert result["card_update_rows"] == 2
    assert result["card_update_zero_row_attempts"] == 5
    assert result["observer_spend_count_calls_excluded"] == 9
    assert result["observer_reset_calls_excluded"] == 1


def test_guardrail_spend_summary_treats_expected_refusal_as_completed_work():
    specs = guardrail_spend_compare.build_specs(
        "early-refusals", count=2, duration=1, units=20,
    )
    rows = [
        {
            "profile": "early-refusals", "index": 0, "api": "chat", "stream": False,
            "outcome": "expected_refusal", "http_status": 422, "total_ms": 10,
            "completed_offset_seconds": .1, "start_delay_ms": .2,
        },
        {
            "profile": "early-refusals", "index": 1, "api": "chat", "stream": False,
            "outcome": "expected_refusal", "http_status": 422, "total_ms": 20,
            "completed_offset_seconds": 1.1, "start_delay_ms": .3,
        },
    ]

    summary = guardrail_spend_compare.summarize_workload(specs, rows, epoch=100)

    assert summary["failure_count"] == 0
    assert summary["expected_outcome_count"] == 2
    assert summary["client_latency_ms"] == {"p50": 10, "p95": 20, "p99": 20}
    assert summary["nonstream_latency_ms"] == {"p50": 10, "p95": 20, "p99": 20}
    assert summary["sse_completion_ms"] is None
    assert summary["operation_counts"] == {"chat:nonstream": 2}
    assert summary["schedule_violation_count"] == 0
    late_rows = [dict(rows[0]), dict(rows[1], start_delay_ms=501)]
    assert guardrail_spend_compare.summarize_workload(
        specs, late_rows, epoch=100,
    )["schedule_violation_count"] == 1


def test_guardrail_spend_rejects_malformed_or_incomplete_success_responses():
    malformed_chat = (
        'data: {"choices":[{"delta":{"content":"ok"}}]}\n'
        'data: {not-json}\n'
        'data: [DONE]\n'
    )
    output, terminal, protocol_error = guardrail_spend_compare.decode_success_body(
        malformed_chat, "chat", True,
    )
    assert output == "ok"
    assert terminal is True
    assert protocol_error is True

    incomplete = json.dumps({
        "status": "incomplete",
        "output": [{"content": [{"text": "synthetic-marker"}]}],
    })
    output, terminal, protocol_error = guardrail_spend_compare.decode_success_body(
        incomplete, "responses", False,
    )
    assert output == "synthetic-marker"
    assert terminal is False
    assert protocol_error is False


def test_guardrail_spend_early_refusal_requires_the_public_pii_reason():
    spec = guardrail_spend_compare.build_specs(
        "early-refusals", count=1, duration=0, units=20,
    )[0]
    blocked = json.dumps({"error": {
        "message": "litellm.UnprocessableEntityError: "
                   + guardrail_spend_compare.PII_BLOCKED_MESSAGE,
        "code": "422",
    }})
    other = json.dumps({"error": {"message": "request validation failed", "code": "422"}})

    blocked_code = guardrail_spend_compare.response_error_code(blocked)
    other_code = guardrail_spend_compare.response_error_code(other)
    assert blocked_code == "pii_blocked"
    assert guardrail_spend_compare.refusal_matches(spec, 422, blocked_code)
    assert other_code == "422"
    assert not guardrail_spend_compare.refusal_matches(spec, 422, other_code)


def test_cpu_sampler_never_reports_missing_cgroups_as_zero_cpu(monkeypatch):
    monkeypatch.setattr(sample_metrics, "run", lambda *args, **kwargs: "unexpected private-value")
    assert sample_metrics.cpu_stat_sample("test") == {}
    def failed(*args, **kwargs):
        raise sample_metrics.subprocess.CalledProcessError(1, ["docker"], stderr="private-value")
    monkeypatch.setattr(sample_metrics, "run", failed)
    assert sample_metrics.cpu_stat_sample("test") == {}


def test_cgroup_collection_is_opt_in_and_does_not_change_existing_sampler(monkeypatch):
    calls = []
    monkeypatch.setattr(sample_metrics, "run", lambda *args, **kwargs: json.dumps(
        {"ID": "a" * 12, "CPUPerc": "50%", "MemUsage": "1MiB / 1GiB"}))
    monkeypatch.setattr(sample_metrics, "cpu_stat_sample", lambda cid: calls.append(cid) or {"usage_usec": 1})
    monkeypatch.setattr(sample_metrics.time, "monotonic", lambda: 42.5)
    assert "cpu_stat" not in sample_metrics.docker_samples({"analyzer": ["a" * 12]}, 1)[0]
    assert "cpu_stat_monotonic_seconds" not in sample_metrics.docker_samples({"analyzer": ["a" * 12]}, 1)[0]
    assert not calls
    row = sample_metrics.docker_samples({"analyzer": ["a" * 12]}, 1, collect_cpu_stats=True)[0]
    assert row["cpu_stat"] == {"usage_usec": 1}
    assert row["cpu_stat_monotonic_seconds"] == 42.5


def test_memory_events_distinguish_limits_from_oom_and_discard_unknown_content():
    result = sample_metrics.parse_memory_stats(
        "low 0\nhigh 3\nmax 7\noom 2\noom_kill 1\nunsafe_private_value 99\n", "1024\n", "2048\n")
    assert result == {"current_bytes": 1024, "limit_bytes": 2048,
                      "events": {"low": 0, "high": 3, "max": 7, "oom": 2, "oom_kill": 1}}
    assert sample_metrics.parse_memory_stats("oom 0", "1", "max")["limit_bytes"] is None
    assert sample_metrics.parse_memory_stats("private-value", "bad", "bad") == {}


def test_missing_memory_cgroups_are_not_reported_as_no_oom(monkeypatch):
    monkeypatch.setattr(sample_metrics, "run", lambda *args, **kwargs: "private-value")
    assert sample_metrics.memory_stat_sample("test") == {}
    monkeypatch.setattr(sample_metrics, "run", lambda *args, **kwargs:
        "oom 0\noom_kill 0\n\n--memory-current--\n100\n\n--memory-max--\n200\n")
    assert sample_metrics.memory_stat_sample("test")["current_bytes"] == 100
    def failed(*args, **kwargs):
        raise sample_metrics.subprocess.CalledProcessError(1, ["docker"], stderr="private-value")
    monkeypatch.setattr(sample_metrics, "run", failed)
    assert sample_metrics.memory_stat_sample("test") == {}


@pytest.mark.parametrize("raw,expected", [
    ("0B / 0B", None), ("0MiB / 2GiB", None), ("", None), (None, None),
    ("private-value", None), ("...MiB / 2GiB", None),
    ("1MiB / 2GiB", 1024**2), ("1.5MiB / 2GiB", 1572864),
])
def test_measured_memory_handles_transitional_zero_without_accepting_zero_limit(raw, expected):
    assert sample_metrics.measured_memory_bytes(raw) == expected


def test_partial_memory_uses_vm_protection_without_inventing_zero_consumption():
    value = sample_metrics.memory_observation([None, 100], 500, at=1,
        container_limit_bytes=1000, vm_min_available_bytes=200)
    assert value["container_total_bytes"] is None and value["known_container_bytes"] == 100
    assert value["protected"] and value["failure"] is None and not value["memory_complete"]
    unknown = sample_metrics.memory_observation([None], None, at=2,
        container_limit_bytes=1000, vm_min_available_bytes=200)
    assert not unknown["protected"] and unknown["container_total_bytes"] is None
    assert unknown["vm_available_bytes"] is None


@pytest.mark.parametrize("values,vm,expected", [
    ([700, 400], 500, "container_memory_guard"),
    ([1100, None], None, "container_memory_guard"),
    ([100, None], 0, "vm_memory_guard"),
    ([100, None], 100, "vm_memory_guard"),
    ([100], None, None),
    ([True, None], None, None),
])
def test_memory_pressure_and_missing_data_are_distinct(values, vm, expected):
    value = sample_metrics.memory_observation(values, vm, at=1,
        container_limit_bytes=1000, vm_min_available_bytes=200)
    assert value["failure"] == expected
    assert value["protected"] == (values == [100] or type(vm) is int)


def test_observer_death_and_staleness_are_failures_even_if_last_sample_was_safe():
    assert sample_metrics.observer_failure({"protected_at": 0}, now=1, alive=True) is None
    assert sample_metrics.observer_failure({"protected_at": 0}, now=21, alive=True) == "memory_observation_stale"
    assert sample_metrics.observer_failure({"protected_at": 1}, now=2, alive=False) == "observer_stopped"
    assert sample_metrics.observer_failure({}, now=2, alive=True) == "memory_observation_stale"
    assert sample_metrics.observer_failure({"protected_at": 3}, now=2, alive=True) == "memory_observation_stale"
    assert sample_metrics.observer_failure({"protected_at": 1, "failure": "vm_memory_guard"},
        now=2, alive=True) == "vm_memory_guard"


def test_error_metadata_keeps_only_bounded_code_and_type():
    class Response:
        @staticmethod
        def json():
            return {
                "error": {
                    "code": "analyzer_overloaded",
                    "type": "service_unavailable",
                    "message": "private-user@example.test",
                }
            }

    assert load_support.response_error_metadata(Response()) == (
        "analyzer_overloaded",
        "service_unavailable",
    )


def test_prometheus_summary_aggregates_only_allowlisted_counters(tmp_path):
    first = tmp_path / "analyzer-metrics-1.prom"
    second = tmp_path / "analyzer-metrics-2.prom"
    first.write_text(
        'ru_presidio_analyzer_requests_total{outcome="success"} 2\n'
        'unsafe_request_content{value="secret"} 1\n',
        encoding="utf-8",
    )
    second.write_text(
        'ru_presidio_analyzer_requests_total{outcome="success"} 3\n',
        encoding="utf-8",
    )

    assert summarize_run.prometheus_counters((first, second)) == {
        'ru_presidio_analyzer_requests_total{outcome="success"}': 5.0
    }


def test_unfinished_requests_are_not_reported_as_success(tmp_path):
    writer = load_support.SafeReportWriter(tmp_path, node="unfinished", metadata={})
    writer.request_started()
    writer.request_started()
    writer.record({"status_code": 200, "total_ms": 10})
    summary = writer.close()
    assert summary["started_request_count"] == 2
    assert summary["request_count"] == summary["success_count"] == 1
    assert summary["unfinished_request_count"] == 1


def test_triton_metrics_allowlist_drops_arbitrary_labels(tmp_path):
    path = tmp_path / "triton.prom"
    path.write_text('nv_inference_exec_count{model="tiny2",version="1"} 3\n'
                    'arbitrary_prompt{value="secret"} 1\n')
    assert summarize_run.prometheus_counters([path]) == {
        'nv_inference_exec_count{model="tiny2",version="1"}': 3.0
    }


def test_matrix_keeps_triton_topology_and_unfinished_work(tmp_path, monkeypatch):
    import compare_runs
    directory = tmp_path / 'case'
    directory.mkdir()
    value = {'request_summary': {'parameters': {'triton_replicas': 2, 'triton_model_instances': 3},
                                 'started_request_count': 10, 'unfinished_request_count': 2}}
    (directory / 'run-summary.json').write_text(json.dumps(value))
    monkeypatch.setattr(sys, 'argv', ['compare_runs.py', str(tmp_path)])
    compare_runs.main()
    row = json.loads((tmp_path / 'matrix-summary.json').read_text())['runs'][0]
    assert row['triton_replicas'] == 2 and row['triton_model_instances'] == 3
    assert row['started_request_count'] == 10 and row['unfinished_request_count'] == 2
