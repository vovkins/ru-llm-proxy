"""Exercise test orchestration without Docker, model downloads or API keys."""
import json
import ipaddress
import os
import signal
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests/e2e"))
import model_smoke
import ner_integration
import ner_test_support as support
import mock_capacity_analyzer as capacity_fixture
from deployment_topology_gate import Gate
from presidio.tests.test_onnx_artifact import fixture_metadata
from presidio.model_artifact import ModelArtifactError


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.setattr(os, "environ", dict(os.environ))


@pytest.mark.parametrize("mode,status,code,retry", [
    ("overloaded", 503, "analyzer_overloaded", 7),
    ("unavailable", 503, "required_ner_unavailable", 5),
    ("ready", 200, None, None),
])
def test_capacity_fixture_does_not_echo_input_or_simulate_detection(monkeypatch, mode, status, code, retry):
    from io import BytesIO
    monkeypatch.setattr(capacity_fixture, "STATE", {"mode": mode, "calls": 0, "health": {}})
    body = b'{"text":"private-synthetic-input"}'
    output = {}
    handler = SimpleNamespace(path="/api/v1/analyze", headers={"Content-Length": str(len(body))},
        rfile=BytesIO(body), _json=lambda status, body, retry_after=None:
            output.update(status=status, body=body, retry_after=retry_after))
    capacity_fixture.Handler.do_POST(handler)
    assert output["status"] == status and output["retry_after"] == retry
    assert capacity_fixture.STATE["calls"] == 1
    assert "private-synthetic-input" not in json.dumps(output)
    if mode == "ready":
        assert output["body"] == {"entities": []}
    else:
        assert output["body"]["detail"]["code"] == code


def test_capacity_fixture_keeps_overload_ready_but_model_failure_unready(monkeypatch):
    health = {"status": "ok", "ner_state": "ready", "analysis_signature": "a" * 64}
    monkeypatch.setattr(capacity_fixture, "STATE", {"mode": "overloaded", "calls": 0, "health": health})
    output = {}
    handler = SimpleNamespace(path="/api/v1/health", _json=lambda status, body:
                              output.update(status=status, body=body))
    capacity_fixture.Handler.do_GET(handler)
    assert output == {"status": 200, "body": health}
    capacity_fixture.STATE["mode"] = "unavailable"
    capacity_fixture.Handler.do_GET(handler)
    assert output["status"] == 503 and output["body"]["ner_state"] == "failed"
    assert health["ner_state"] == "ready"


def test_ner_ci_tracks_analyzer_routing_fixtures():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    for trigger in ("pull_request", "push"):
        assert "tests/e2e/analyzer_routing_checks.py" in triggers[trigger]["paths"]
        assert "tests/e2e/mock_capacity_analyzer.py" in triggers[trigger]["paths"]


def test_wait_ready_has_a_total_deadline():
    now = [0]
    probes = []
    def sleep(value):
        now[0] += value
    with pytest.raises(TimeoutError):
        support.wait_ready(lambda: probes.append(True) or False, 2.5, sleep=sleep, clock=lambda: now[0])
    assert now[0] == 2.5
    assert len(probes) == 4


def test_wait_ready_stops_after_first_success():
    probes = iter([False, True, False])
    support.wait_ready(lambda: next(probes), 5, sleep=lambda _: None)
    assert next(probes) is False


@pytest.mark.parametrize("output", ["not-an-image", "sha256:short", ""])
def test_invalid_image_identity_is_not_accepted(monkeypatch, output):
    monkeypatch.setattr(support, "docker", lambda *a, **k: SimpleNamespace(stdout=output))
    with pytest.raises(RuntimeError, match="identity"):
        support.image_id("tag")


@pytest.mark.parametrize("exception", [subprocess.TimeoutExpired("probe", 1), KeyboardInterrupt()])
def test_offline_probe_removes_its_container_on_failure(monkeypatch, exception):
    calls = []
    def fail(*args, **kwargs):
        calls.append(args)
        raise exception
    monkeypatch.setattr(support, "docker", fail)
    monkeypatch.setattr(support.subprocess, "run", lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0))
    with pytest.raises(type(exception)):
        support.offline_probe("image", "python", "check.py")
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[-1][0] == ["docker", "rm", "-f", name]
    assert "--network" in calls[0] and "none" in calls[0]


@pytest.mark.parametrize("mismatch", [False, True])
def test_both_images_must_match_the_checkout_and_each_other(monkeypatch, mismatch):
    _, artifact = fixture_metadata()
    expected = {"model_id": artifact["source_model_id"], "revision": artifact["source_revision"],
                "onnx_sha256": artifact["onnx_sha256"]}
    peer = dict(expected, onnx_sha256="f" * 64) if mismatch else expected
    replies = iter([artifact, peer])
    monkeypatch.setattr(support, "offline_probe", lambda *a, **k: SimpleNamespace(stdout=json.dumps(next(replies))))
    if mismatch:
        with pytest.raises(RuntimeError, match="same trusted"):
            support.identities({"presidio-analyzer": "a", "ner-triton": "t"})
    else:
        assert support.identities({"presidio-analyzer": "a", "ner-triton": "t"}) == expected


def test_source_mismatch_cannot_be_learned_from_the_server(monkeypatch):
    _, artifact = fixture_metadata()
    artifact["source_revision"] = "main"
    monkeypatch.setattr(support, "offline_probe", lambda *a, **k: SimpleNamespace(stdout=json.dumps(artifact)))
    with pytest.raises(ModelArtifactError):
        support.identities({"presidio-analyzer": "a", "ner-triton": "t"})


@pytest.mark.parametrize("internal", [True, False])
def test_network_isolation_is_checked_not_assumed(monkeypatch, internal):
    monkeypatch.setattr(support, "docker", lambda *a, **k: SimpleNamespace(stdout=json.dumps([{"Internal": internal}])))
    if internal:
        support.check_internal_network("test")
    else:
        with pytest.raises(RuntimeError):
            support.check_internal_network("test")


@pytest.fixture
def empty_node_link():
    return {"Name": "ru-node-routing-0123abcd-link", "Driver": "bridge", "Internal": True,
            "Containers": {}, "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]}}


@pytest.mark.parametrize("role", ["routing", "roles"])
@pytest.mark.parametrize("cidr", ["10.80.0.0/24", "172.28.0.0/16", "172.28.0.0/27"])
def test_node_link_reuses_docker_cidr_with_explicit_internal_subnet(monkeypatch, empty_node_link, role, cidr):
    name = "ru-node-" + role + "-0123abcd-link"
    empty_node_link["Name"] = name
    empty_node_link["IPAM"]["Config"][0]["Subnet"] = cidr
    calls = []
    def docker(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=json.dumps([empty_node_link]) if args[:2] == ("network", "inspect") else "")
    monkeypatch.setattr(support, "docker", docker)
    subnet = support.configure_test_ipv4_subnet(name)
    assert subnet == ipaddress.IPv4Network(cidr)
    assert all(subnet.network_address + n in subnet.hosts() for n in (20, 21, 22, 23, 24))
    assert calls == [("network", "inspect", name), ("network", "rm", name),
                     ("network", "create", "--internal", "--subnet", cidr, name)]


@pytest.mark.parametrize("name", [None, 1, "ru-llm-proxy_ru-llm-proxy", "ru-node-routing-other-link",
                                "ru-node-roles-0123abcd-local-a"])
def test_node_link_rejects_unowned_names_without_docker(monkeypatch, name):
    calls = []
    monkeypatch.setattr(support, "docker", lambda *a, **k: calls.append(a))
    with pytest.raises(RuntimeError, match="owned"):
        support.configure_test_ipv4_subnet(name)
    assert calls == []


@pytest.mark.parametrize("invalid", ["wrong-name", "external", "overlay", "attached", "missing-containers",
                                   "ipv6", "small", "host-bits", "invalid-cidr", "no-config", "two-subnets",
                                   "not-json", "not-a-list", "empty-list", "two-networks"])
def test_node_link_rejects_unsafe_or_invalid_inspect_before_mutation(monkeypatch, empty_node_link, invalid):
    name = empty_node_link["Name"]
    if invalid == "wrong-name":
        empty_node_link["Name"] = "private-other-network"
    elif invalid == "external":
        empty_node_link["Internal"] = False
    elif invalid == "overlay":
        empty_node_link["Driver"] = "overlay"
    elif invalid == "attached":
        empty_node_link["Containers"] = {"private-container": {}}
    elif invalid == "missing-containers":
        empty_node_link.pop("Containers")
    elif invalid in {"ipv6", "small", "host-bits", "invalid-cidr"}:
        empty_node_link["IPAM"]["Config"][0]["Subnet"] = {
            "ipv6": "fd00::/64", "small": "172.28.0.0/28", "host-bits": "172.28.0.1/16",
            "invalid-cidr": "private-cidr"}[invalid]
    elif invalid == "no-config":
        empty_node_link["IPAM"]["Config"] = []
    elif invalid == "two-subnets":
        empty_node_link["IPAM"]["Config"].append({"Subnet": "fd00::/64"})
    raw = json.dumps([empty_node_link])
    raw = {"not-json": "private-invalid-json", "not-a-list": "{}", "empty-list": "[]",
           "two-networks": json.dumps([empty_node_link, empty_node_link])}.get(invalid, raw)
    calls = []
    monkeypatch.setattr(support, "docker", lambda *a, **k: calls.append(a) or SimpleNamespace(stdout=raw))
    with pytest.raises(RuntimeError, match="empty internal bridge") as captured:
        support.configure_test_ipv4_subnet(name)
    assert calls == [("network", "inspect", name)]
    assert "private" not in str(captured.value)


@pytest.mark.parametrize("operation", ["inspect", "rm", "create"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_node_link_command_failure_is_not_retried_or_replaced(monkeypatch, empty_node_link, operation, interrupted):
    name = empty_node_link["Name"]
    exc = KeyboardInterrupt() if interrupted else subprocess.CalledProcessError(125, ["docker", "network", operation])
    calls = []
    def docker(*args, **kwargs):
        calls.append(args)
        if args[1] == operation:
            raise exc
        return SimpleNamespace(stdout=json.dumps([empty_node_link]))
    monkeypatch.setattr(support, "docker", docker)
    with pytest.raises(type(exc)) as captured:
        support.configure_test_ipv4_subnet(name)
    assert captured.value is exc
    assert [command[1] for command in calls] == ["inspect", "rm", "create"][:["inspect", "rm", "create"].index(operation) + 1]


@pytest.mark.parametrize("module", ["node_routing_checks", "node_role_checks"])
@pytest.mark.parametrize("interrupted", [False, True])
def test_node_scenarios_clean_up_if_link_configuration_fails(monkeypatch, module, interrupted):
    import importlib
    node = importlib.import_module(module)
    commands, cleanup, configured = [], [], []
    previous = dict(os.environ)
    exc = KeyboardInterrupt() if interrupted else subprocess.CalledProcessError(125, ["docker", "network", "create"])
    def configure(name):
        configured.append(name)
        raise exc
    monkeypatch.setattr(node, "configure_test_ipv4_subnet", configure)
    monkeypatch.setattr(node, "output", lambda *a: commands.append(a) or "")
    monkeypatch.setattr(node.subprocess, "run", lambda a, **k:
                        cleanup.append(a) or SimpleNamespace(stdout=b"", stderr=b"", returncode=0))
    if module == "node_role_checks":
        monkeypatch.setattr(node, "image_id", lambda image: image)
    with pytest.raises(type(exc)) as captured:
        (node.check_node_responses if module == "node_routing_checks" else node.check_node_roles)()
    assert captured.value is exc and len(configured) == 1
    assert all(command[:2] == ("network", "create") for command in commands)
    assert ["docker", "network", "rm", configured[0]] in cleanup
    assert dict(os.environ) == previous


@pytest.mark.parametrize("pool,attempts", [("A", 1), ("B", 1), ("A", 2)])
def test_node_client_route_matches_central_and_local_field(pool, attempts):
    from node_role_checks import route_evidence

    endpoint = "172.25.0.21:5001"
    target = "127.0.0.1:5002" if pool == "A" else endpoint
    central = {"upstream": target if attempts == 1 else f"{endpoint}, {target}",
               "upstream_status": "200" if attempts == 1 else "502, 200",
               "request_id": "test-id", "field": "0", "status": 200}
    local = dict(central, upstream="172.26.0.2:5001", upstream_status="200")
    primary, compute = ([central, local], []) if pool == "A" else ([central], [local])
    assert route_evidence(primary, compute, endpoint) == {"pool": pool, "attempts": attempts}


@pytest.mark.parametrize("fault", ["id", "field", "replay", "extra", "no_post"])
def test_node_client_route_rejects_uncorrelated_or_ambiguous_evidence(fault):
    from node_role_checks import route_evidence

    endpoint = "172.25.0.21:5001"
    central = {"upstream": endpoint, "upstream_status": "200", "request_id": "test-id", "field": "0", "status": 200}
    local = dict(central, upstream="172.26.0.2:5001")
    primary, compute = [central], [local]
    if fault == "id":
        local["request_id"] = "another-id"
    elif fault == "field":
        local["field"] = "1"
    elif fault == "replay":
        central.update(upstream=", ".join([endpoint] * 3), upstream_status="502, 502, 200")
    elif fault == "extra":
        primary.append(dict(local))
    else:
        primary.clear()
    with pytest.raises((AssertionError, ValueError)):
        route_evidence(primary, compute, endpoint)


def test_diagnostic_report_does_not_copy_container_secrets(monkeypatch):
    data = [{"Name": "/test", "Image": "sha256:test", "RestartCount": 0,
             "Config": {"Env": ["PASSWORD=not-for-report"]}, "State": {
                 "Status": "running", "ExitCode": 0, "OOMKilled": False,
                 "Health": {"Status": "healthy", "Log": [{"Output": "private payload"}]}}}]
    monkeypatch.setattr(support, "docker", lambda *a, **k: SimpleNamespace(stdout=json.dumps(data)))
    result = support.container_states(["one"])
    assert result[0]["health"] == "healthy"
    assert "not-for-report" not in json.dumps(result)
    assert "private payload" not in json.dumps(result)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tool", [False, True])
@pytest.mark.parametrize("password_only", [False, True])
def test_password_mock_echo_selection_does_not_change_the_request(stream, tool, password_only):
    import mock_openai_upstream as mock

    payload = {"messages": [{"role": "user", "content": "<PASSWORD_9>"},
                             {"role": "user", "content": "STOCK_BRIDGE_ECHO Пар<PERSON_1>: <PASSWORD_1>"}],
               "stream": stream}
    if password_only:
        payload["k07_password_echo"] = True
    if tool:
        payload["tools"] = [{"type": "function", "function": {"name": "save"}}]
    original = json.dumps(payload, sort_keys=True)
    output = {}
    handler = SimpleNamespace(
        _write_json=lambda status, body: output.update(status=status, body=body),
        _write_sse=lambda events: output.update(events=events),
    )
    mock.Handler._write_chat_bridge_echo(handler, payload)
    expected = ["<PASSWORD_1>"] if password_only else ["<PASSWORD_9>", "<PERSON_1>", "<PASSWORD_1>"]
    if stream:
        chunks = [event[1] for event in output["events"] if isinstance(event[1], dict)]
        if tool:
            actual = "".join(call.get("function", {}).get("arguments", "")
                             for event in chunks for call in event["choices"][0]["delta"].get("tool_calls", []))
        else:
            actual = "".join(event["choices"][0]["delta"].get("content", "") for event in chunks)
    else:
        assert output["status"] == 200
        message = output["body"]["choices"][0]["message"]
        actual = message["tool_calls"][0]["function"]["arguments"] if tool else message["content"]
    assert (json.loads(actual)["values"] if tool else actual) == (expected if tool else " / ".join(expected))
    assert json.dumps(payload, sort_keys=True) == original


@pytest.mark.parametrize("exception", [RuntimeError("readiness"), KeyboardInterrupt()])
def test_model_smoke_cleans_up_and_reports_failure(monkeypatch, tmp_path, exception):
    monkeypatch.setattr(model_smoke, "Context", lambda **k: SimpleNamespace(
        model={"services": {"nginx": {"image": "nginx:test"}}}, start_timeout=1))
    monkeypatch.setattr(model_smoke, "image_id", lambda x: x)
    monkeypatch.setattr(model_smoke, "identities", lambda x: {"revision": "test"})
    monkeypatch.setattr(model_smoke, "offline_probe", lambda *a: None)
    monkeypatch.setattr(model_smoke, "check_internal_network", lambda *a: None)
    monkeypatch.setattr(model_smoke, "docker", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(model_smoke, "wait_ready", lambda *a, **k: (_ for _ in ()).throw(exception))
    calls = []
    monkeypatch.setattr(model_smoke.subprocess, "run", lambda args, **k:
                        calls.append(args) or SimpleNamespace(stdout="", returncode=0))
    report = tmp_path / "model.json"
    with pytest.raises(type(exception)):
        model_smoke.run("analyzer", "triton", report)
    assert any(call[1:3] == ["rm", "-f"] for call in calls)
    assert any(call[1:3] == ["network", "rm"] for call in calls)
    result = json.loads(report.read_text())
    assert result["status"] == "failed" and result["cleanup_ok"]
    assert result["phase"] == "readiness"


@pytest.mark.parametrize("suite", ["model", "proxy", "all"])
def test_missing_images_fail_before_a_provider_gate(monkeypatch, tmp_path, suite):
    monkeypatch.setattr(ner_integration, "image_id", lambda _: (_ for _ in ()).throw(RuntimeError("missing image")))
    calls = []
    monkeypatch.setattr(ner_integration, "run_child", lambda *a, **k: calls.append(a))
    with pytest.raises(RuntimeError):
        ner_integration.run(suite, report_dir=tmp_path)
    assert calls == []
    result = json.loads((tmp_path / f"integration-{suite}.json").read_text())
    assert result["status"] == "failed" and result["phase"] == "images"


def test_build_uses_synthetic_env_and_dedicated_tags(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(ner_integration, "docker", lambda *a, **k: calls.append((a, k)))
    ner_integration.build_images(tmp_path, ["presidio-analyzer", "ner-triton"], support.IMAGE_TAGS["presidio-analyzer"])
    args, kwargs = calls[0]
    assert args[args.index("--env-file") + 1] == str(ROOT / ".env.example")
    assert kwargs["env"]["CODEX_LB_API_KEY"] == "build-only"
    assert args[-3:] == ("build", "presidio-analyzer", "ner-triton")
    override = json.loads((tmp_path / "build.json").read_text())
    assert all(v["image"].startswith("ru-llm-proxy-ner-tests:") for v in override["services"].values())


@pytest.mark.parametrize("interrupted", [subprocess.TimeoutExpired("child", 1), KeyboardInterrupt()])
def test_child_interruption_gives_the_shell_a_chance_to_clean_up(monkeypatch, interrupted):
    class Child:
        pid = 12345
        calls = 0
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def poll(self):
            return None
        def wait(self, timeout):
            self.calls += 1
            if self.calls == 1:
                raise interrupted
            return 0
    child = Child()
    kills = []
    monkeypatch.setattr(support.subprocess, "Popen", lambda *a, **k: child)
    monkeypatch.setattr(support.os, "killpg", lambda *a: kills.append(a))
    with pytest.raises(type(interrupted)):
        support.run_child(["test"])
    assert kills == [(child.pid, signal.SIGTERM)]
    assert child.calls == 2


def test_topology_gate_cannot_pass_without_any_model_images(tmp_path, monkeypatch):
    import deployment_topology_gate as module
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    monkeypatch.setattr(gate, "sample_memory", lambda: None)
    monkeypatch.setattr(module, "image_id", lambda _: (_ for _ in ()).throw(RuntimeError("missing image")))
    with pytest.raises(RuntimeError):
        gate.run()
    assert gate.result["status"] == "failed"
    assert gate.result["phase"] == "identity"
    assert gate.result["cases"] == []


def test_cleanup_failure_cannot_leave_a_passed_report(tmp_path, monkeypatch):
    import deployment_topology_gate as module
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    gate.result["status"] = "passed"
    gate.last_context = SimpleNamespace(command=["docker", "compose"], environment={}, container_ids=lambda: [])
    monkeypatch.setattr(module, "container_states", lambda _: [])
    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(
        subprocess.CalledProcessError(1, "docker")))
    with pytest.raises(subprocess.CalledProcessError):
        gate.cleanup()
    assert gate.result["status"] == "failed" and gate.result["cleanup_ok"] is False


@pytest.mark.parametrize("stack", ["litellm-presidio", "litellm-presidio-codex-lb"])
@pytest.mark.parametrize("topology", ["functional", "production"])
@pytest.mark.parametrize("count", [1, 2])
def test_topology_context_is_offline_isolated_and_uses_small_test_resources(tmp_path, stack, topology, count):
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    gate.ipv4_subnet = "172.28.0.0/16"
    before = gate.secrets()
    working_files = {path: path.read_bytes() for path in ROOT.glob("docker-compose*.yml")}
    ctx = gate.context(stack, topology, "mask", triton_replicas=count)
    overlay = json.loads(gate.overlay.read_text())
    assert overlay["networks"]["ru-llm-proxy"] == {
        "internal": True, "ipam": {"config": [{"subnet": "172.28.0.0/18"}]}}
    assert overlay["networks"]["test-ingress"] == {"ipam": {"config": [{"subnet": "172.28.64.0/18"}]}}
    used_networks = {network for service in ctx.model["services"].values() for network in service.get("networks", [])}
    assert used_networks == set(overlay["networks"])
    assert all(network.get("ipam", {}).get("config") for network in overlay["networks"].values())
    assert overlay["services"]["nginx"]["networks"][:2] == ["ru-llm-proxy", "test-ingress"]
    assert "container_name" not in overlay["services"]["ner-triton"]
    assert ctx.counts["ner-triton"] == (count if topology == "production" else 1)
    assert ctx.counts["presidio-analyzer"] == (2 if topology == "production" else 1)
    if topology == "production":
        assert ctx.values["LITELLM_MEMORY"] == "2g"
    assert gate.secrets() == before
    assert str(ROOT / ".env") != str(ctx.env_file)
    assert all(path.read_bytes() == body for path, body in working_files.items())


def test_topology_context_requires_subnet_without_contacting_docker(tmp_path, monkeypatch):
    import deployment_topology_gate as topology
    monkeypatch.setattr(topology, "docker", lambda *a: pytest.fail("Unexpected Docker call"))
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    with pytest.raises(RuntimeError, match="IPv4 subnet"):
        gate.context("litellm-presidio", "functional", "mask")
    assert not gate.overlay.exists() and gate.last_context is None


@pytest.mark.parametrize("subnet", ["172.28.0.0/16", "10.231.0.0/24", "10.231.0.0/25"])
@pytest.mark.parametrize("extended", [False, True])
def test_all_topology_networks_have_disjoint_explicit_subnets(subnet, extended):
    from deployment_topology_gate import topology_networks
    networks = topology_networks(subnet, extended)
    assert set(networks) == ({"ru-llm-proxy", "test-ingress", "codex-lb-proxy", "codex-lb-database"}
                             if extended else {"ru-llm-proxy", "test-ingress"})
    children = [ipaddress.IPv4Network(network["ipam"]["config"][0]["subnet"]) for network in networks.values()]
    assert all(child.subnet_of(ipaddress.IPv4Network(subnet)) and child.num_addresses >= 32 for child in children)
    assert not any(a.overlaps(b) for i, a in enumerate(children) for b in children[i + 1:])
    assert {name for name, network in networks.items() if network.get("internal")} == (
        {"ru-llm-proxy", "codex-lb-database"} if extended else {"ru-llm-proxy"})
    assert not any(network.get("external") or network.get("name") for network in networks.values())


@pytest.mark.parametrize("subnet", [None, "private-invalid", "fd00::/64", "172.28.0.1/16",
                                     "172.28.0.0/26", "172.28.0.0/32"])
def test_invalid_or_small_topology_subnet_fails_before_a_stand_is_created(subnet):
    from deployment_topology_gate import topology_networks
    with pytest.raises(RuntimeError, match="at least 30 hosts") as captured:
        topology_networks(subnet, True)
    assert "private" not in str(captured.value)


@pytest.mark.parametrize("configs", [
    [{"Subnet": "172.28.0.0/16", "Gateway": "172.28.0.1"}],
    [{"Subnet": "fd00::/64"}, {"Subnet": "172.28.0.0/16"}],
])
def test_test_network_subnet_is_read_from_docker_not_hardcoded(monkeypatch, configs):
    import triton_routing_checks as routing
    calls = []
    monkeypatch.setattr(routing, "output", lambda *args: calls.append(args) or json.dumps(
        [{"Internal": True, "IPAM": {"Config": configs}}]))
    assert routing.network_ipv4_subnet("test-only-network") == "172.28.0.0/16"
    assert calls == [("network", "inspect", "test-only-network")]


@pytest.mark.parametrize("data", [
    "not-json", "[]", "null", "{}", json.dumps([None]),
    json.dumps([{"Internal": True}]),
    *[json.dumps([{"Internal": True, "IPAM": {"Config": config}}]) for config in (
        None, {}, [], [{}], [{"Subnet": "private-invalid-value"}],
        [{"Subnet": "172.28.0.1/16"}], [{"Subnet": "172.28.0.0/31"}],
        [{"Subnet": "fd00::/64"}],
        [{"Subnet": "172.28.0.0/16"}, {"Subnet": "172.29.0.0/16"}],
    )],
    json.dumps([{"Internal": False, "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]}}]),
])
def test_missing_or_invalid_test_network_subnet_fails_closed(monkeypatch, data):
    import triton_routing_checks as routing
    monkeypatch.setattr(routing, "output", lambda *args: data)
    with pytest.raises(RuntimeError, match="one usable IPv4 subnet") as captured:
        routing.network_ipv4_subnet("test-only-network")
    assert "private" not in str(captured.value)


@pytest.mark.parametrize("failure", [None, "metadata", "post", "cleanup", "interrupt"])
def test_no_replay_subnet_is_returned_only_after_successful_check_and_cleanup(monkeypatch, failure):
    import triton_routing_checks as routing
    calls = []

    def output(*args):
        calls.append(args)
        if args[:2] == ("network", "inspect"):
            if failure == "interrupt":
                raise KeyboardInterrupt
            return "[]" if failure == "metadata" else json.dumps([
                {"Internal": True, "IPAM": {"Config": [{"Subnet": "172.28.0.0/16"}]}}])
        if args[0] == "inspect":
            prefix = args[1].removesuffix("-nginx")
            return json.dumps([{"NetworkSettings": {"Networks": {prefix: {"IPAddress": "172.28.0.4"}}}}])
        if args[0] == "exec" and "urllib.error" in args[-1]:
            return "200" if failure == "post" else "503"
        if args[0] == "exec" and "/count" in args[-1]:
            return "0" if args[1].endswith("-a") else "1"
        return "test-output"

    cleanup = []
    def run(args, **kwargs):
        cleanup.append(args)
        return SimpleNamespace(returncode=1 if failure == "cleanup" and args[1:3] == ["network", "rm"] else 0)

    monkeypatch.setattr(routing, "output", output)
    monkeypatch.setattr(routing, "wait_ready", lambda *a: None)
    monkeypatch.setattr(routing.subprocess, "run", run)
    if failure:
        error = {"metadata": RuntimeError, "post": AssertionError, "cleanup": RuntimeError,
                 "interrupt": KeyboardInterrupt}[failure]
        with pytest.raises(error):
            routing.check_no_replay()
    else:
        assert routing.check_no_replay() == {"check": "single_post_no_replay", "status": "passed",
                                            "peer_post_counts": [0, 1], "ipv4_subnet": "172.28.0.0/16"}
    prefix = calls[0][-1]
    assert cleanup[0] == ["docker", "rm", "-f", prefix + "-nginx", prefix + "-a", prefix + "-b"]
    assert cleanup[1] == ["docker", "network", "rm", prefix]
    if failure == "cleanup":
        assert cleanup[2] == ["docker", "network", "inspect", prefix]


@pytest.mark.parametrize("cleanup_failed", [False, True])
def test_topology_run_uses_subnet_only_after_no_replay_cleanup(monkeypatch, tmp_path, cleanup_failed):
    import deployment_topology_gate as topology
    import triton_routing_checks as routing
    import analyzer_routing_checks as analyzer_routing
    import node_routing_checks as node_routing
    import node_role_checks as node_roles
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    calls = []
    result = {"check": "single_post_no_replay", "status": "passed", "ipv4_subnet": "172.28.0.0/16"}
    def no_replay():
        if cleanup_failed:
            raise RuntimeError("No-replay test network cleanup failed")
        return result
    def context(*args, **kwargs):
        calls.append(gate.ipv4_subnet)
        raise RuntimeError("Stop before starting test containers")
    monkeypatch.setattr(gate, "sample_memory", lambda: None)
    monkeypatch.setattr(gate, "context", context)
    monkeypatch.setattr(topology, "image_id", lambda value: value)
    monkeypatch.setattr(topology, "identities", lambda images: {})
    monkeypatch.setattr(routing, "check_no_replay", no_replay)
    monkeypatch.setattr(analyzer_routing, "check_analyzer_responses", lambda: {"status": "passed"})
    monkeypatch.setattr(node_routing, "check_node_responses", lambda **_: {"status": "passed"})
    monkeypatch.setattr(node_roles, "check_node_roles", lambda *_: {"status": "passed"})
    with pytest.raises(RuntimeError):
        gate.run()
    assert calls == ([] if cleanup_failed else ["172.28.0.0/16"])
    assert gate.ipv4_subnet == (None if cleanup_failed else "172.28.0.0/16")
    assert gate.result["checks"] == ([] if cleanup_failed else [result, *[{"status": "passed"}] * 3])


def test_all_new_analyzer_tests_run_in_baseline_ci():
    workflow = yaml.safe_load((ROOT / ".github/workflows/baseline.yml").read_text())
    steps = workflow["jobs"]["recognizer-api"]["steps"]
    assert any(step.get("run") == "make test-recognizers" for step in steps)
    for module in ("test_triton_resilience.py", "test_onnx_artifact.py", "test_numpy_runtime.py",
                   "test_analyzer_budget.py", "test_ner_value_repair.py", "test_triton_service.py"):
        assert (ROOT / "presidio/tests" / module).is_file()


def test_ci_paths_include_every_shared_runtime_test_helper():
    import fnmatch
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    for event in ("push", "pull_request"):
        patterns = triggers[event]["paths"]
        for name in ("model_smoke.py", "ner_integration.py", "ner_test_support.py",
                     "dynamic_padding_checks.py",
                     "triton_routing_checks.py", "deployment_topology_gate.py", "topology_diagnostics.py",
                     "node_routing_checks.py", "node_timeout_budget_checks.py", "node_role_checks.py",
                     "mock_node_analyzer.py", "mock_syn_blackhole.py", "syn_capability_check.py",
                     "topology-resources.env", "nginx.ner-proxy.conf", "check_responses_history.py"):
            assert any(fnmatch.fnmatch("tests/e2e/" + name, pattern) for pattern in patterns), (event, name)
    assert workflow["permissions"] == {"contents": "read"}
    assert "pull_request_target" not in triggers


def test_independent_groups_continue_but_any_failure_is_fatal():
    calls, results = [], []
    def fail():
        calls.append("failed")
        raise AssertionError(("known_case", "do not include this request body"))
    with pytest.raises(RuntimeError, match="independent"):
        support.run_checks([("first", fail), ("next", lambda: calls.append("passed"))],
                           results, case_ids=["known_case"])
    assert calls == ["failed", "passed"]
    assert results == [
        {"check": "first", "status": "failed", "error_type": "AssertionError", "case_id": "known_case"},
        {"check": "next", "status": "passed"},
    ]
    assert "request body" not in json.dumps(results)


def test_successful_independent_groups_do_not_report_a_failure():
    results = []
    support.run_checks([("one", lambda: None), ("two", lambda: None)], results)
    assert [row["status"] for row in results] == ["passed", "passed"]


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(143)])
def test_interruption_does_not_start_more_independent_groups(exc):
    results, calls = [], []
    def stop():
        raise exc
    with pytest.raises(type(exc)):
        support.run_checks([("stop", stop), ("never", lambda: calls.append(True))], results)
    assert not calls
    assert results == [{"check": "stop", "status": "interrupted", "error_type": type(exc).__name__}]


def test_arbitrary_exception_text_is_not_a_reported_case_id():
    results = []
    with pytest.raises(RuntimeError):
        support.run_checks([("private", lambda: (_ for _ in ()).throw(
            ValueError(("not-a-corpus-id", "private data"))))], results, case_ids=["known_case"])
    assert "not-a-corpus-id" not in json.dumps(results)
    assert "private data" not in json.dumps(results)


def test_known_case_prefix_and_http_code_are_value_free_diagnostics():
    from urllib.error import HTTPError
    results = []
    checks = [("assertion", lambda: (_ for _ in ()).throw(AssertionError("known_case: private request body"))),
              ("http", lambda: (_ for _ in ()).throw(HTTPError("http://private", 503, "private error", {}, None)))]
    with pytest.raises(RuntimeError):
        support.run_checks(checks, results, case_ids=["known_case"])
    assert results[0]["case_id"] == "known_case"
    assert results[1]["http_status"] == 503
    assert "private" not in json.dumps(results)


@pytest.mark.parametrize("stderr", [
    "docker: private-token: invalid endpoint settings: user specified IP address is supported only when connecting to networks with user configured subnets private-body",
    b"docker: private-token: invalid endpoint settings: user specified IP address is supported only when connecting to networks with user configured subnets private-body\xff",
])
def test_recovery_diagnostic_reports_only_canonical_error_signatures(stderr):
    import triton_routing_checks as routing
    exc = subprocess.CalledProcessError(125, ["docker", "run", "--env", "private-token"],
                                       output="private-stdout", stderr=stderr)
    result = routing._command_diagnostic(exc)
    assert result["operation"] == "docker run" and result["returncode"] == 125
    assert result["stderr_classes"] == ["explicit_ip_requires_configured_subnet", "invalid_endpoint_settings"]
    assert "user configured subnet" in result["stderr_excerpt"]
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("stderr", [None, "", "Bearer private-token\nrequest=private-body", b"\xffprivate-token"])
def test_unrecognized_recovery_stderr_is_not_disclosed(stderr):
    import triton_routing_checks as routing
    result = routing._command_diagnostic(subprocess.CalledProcessError(1, ["docker", "exec", "private"], stderr=stderr))
    assert result["stderr_classes"] == []
    assert result["stderr_excerpt"] == "stderr omitted: no allowlisted diagnostic"
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("phase", ["network-setup", "fixture-startup", "healthy-head", "connect-timeout"])
def test_node_routing_phase_uses_fixed_labels(phase, capsys):
    import node_routing_checks as routing
    progress = {}
    routing.routing_phase(progress, phase)
    assert progress == {"phase": phase, "status": "running"}
    assert json.loads(capsys.readouterr().out.removeprefix("NER NODE ROUTING ")) == progress
    with pytest.raises(ValueError, match="Unknown"):
        routing.routing_phase(progress, "private-token")
    assert "private" not in json.dumps(progress) + capsys.readouterr().out


@pytest.mark.parametrize("exception", [
    AssertionError(("private request", {"Authorization": "Bearer private-token"})),
    subprocess.TimeoutExpired(["docker", "exec", "private-token"], 1,
                              output=b"private stdout", stderr=b"private stderr"),
    subprocess.CalledProcessError(125, ["docker", "run", "private-token"],
                                 output="private stdout", stderr="address already in use private-token"),
    KeyboardInterrupt(), SystemExit(143),
])
def test_node_routing_failure_does_not_disclose_exception_values(exception):
    import node_routing_checks as routing
    result = routing.routing_failure("fixture-startup", exception)
    assert result["phase"] == "fixture-startup"
    assert result["status"] == ("failed" if isinstance(exception, Exception) else "interrupted")
    assert result["error_type"] == type(exception).__name__
    if isinstance(exception, subprocess.CalledProcessError):
        assert result["operation"] == "docker run" and result["returncode"] == 125
        assert result["stderr_classes"] == ["address_in_use"]
    else:
        assert result["operation"] == "check"
    assert "private" not in json.dumps(result)
    with pytest.raises(ValueError, match="Unknown"):
        routing.routing_failure("private-token", exception)


@pytest.mark.parametrize("raw", ["private stdout " * 5000, b"private stdout\xff" * 5000])
@pytest.mark.parametrize("timeout", [False, True])
def test_node_command_output_is_private_and_bounded(tmp_path, raw, timeout):
    import node_routing_checks as routing
    exc = (subprocess.TimeoutExpired(["private command"], 1, output=raw, stderr=raw) if timeout else
           subprocess.CalledProcessError(125, ["private command"], output=raw, stderr=raw))
    routing.private_command_output(tmp_path, exc)
    for field in ("stdout", "stderr"):
        path = tmp_path / ("command." + field)
        assert path.stat().st_mode & 0o777 == 0o600
        assert len(path.read_bytes()) == 16384
        assert b"private stdout" in path.read_bytes()
    assert sorted(path.name for path in tmp_path.iterdir()) == ["command.stderr", "command.stdout"]


@pytest.mark.parametrize("failure", [None, "bind", "filter", "filter-errno", "listen", "marker", "waiting"])
def test_syn_fixture_reports_stages_without_changing_socket_or_wait(monkeypatch, capsys, failure):
    import mock_syn_blackhole as syn
    operations, filters, closed = [], [], []
    exc = KeyboardInterrupt() if failure == "waiting" else RuntimeError("private-body")
    def operation(name, value):
        operations.append((name, value))
        if failure == name:
            raise exc
    class Listener:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            closed.append(True)
        def bind(self, address):
            operation("bind", address)
        def fileno(self):
            return 17
        def listen(self, backlog):
            operation("listen", backlog)
    def setsockopt(fd, level, option, pointer, size):
        program = pointer._obj
        instruction = program.instructions[0]
        filters.append((fd, level, option, size, program.length, instruction.code, instruction.k))
        operation("filter", option)
        return 1 if failure == "filter-errno" else 0
    def path(value):
        assert value == "/tmp/blackhole-ready"
        return SimpleNamespace(touch=lambda: operation("marker", value))
    monkeypatch.setattr(syn.socket, "socket", lambda: Listener())
    monkeypatch.setattr(syn.ctypes, "CDLL", lambda *a, **k: SimpleNamespace(setsockopt=setsockopt))
    monkeypatch.setattr(syn.ctypes, "get_errno", lambda: 13)
    monkeypatch.setattr(syn, "Path", path)
    monkeypatch.setattr(syn.threading, "Event", lambda: SimpleNamespace(wait=lambda seconds: operation("waiting", seconds)))
    if failure:
        with pytest.raises(PermissionError if failure == "filter-errno" else type(exc)) as caught:
            syn.serve()
        if failure != "filter-errno":
            assert caught.value is exc
    else:
        syn.serve()
        assert operations == [("bind", ("0.0.0.0", 5001)), ("filter", 26),
                              ("listen", 8), ("marker", "/tmp/blackhole-ready"), ("waiting", 600)]
    assert closed == [True]
    if failure != "bind":
        assert filters == [(17, syn.socket.SOL_SOCKET, 26, syn.ctypes.sizeof(syn.Program), 1, 0x06, 0)]
    public = capsys.readouterr().out
    assert "private-body" not in public
    events = [json.loads(line.removeprefix(syn.EVENT_PREFIX)) for line in public.splitlines()]
    if failure:
        last = events[-1]
        assert last["phase"] == ("filter" if failure == "filter-errno" else failure)
        assert last["status"] == ("interrupted" if failure == "waiting" else "failed")
        assert last["errno"] == (13 if failure == "filter-errno" else None)
    else:
        assert events[-2:] == [{"phase": "marker", "status": "passed"}, {"phase": "waiting", "status": "started"}]


def test_syn_fixture_event_rejects_untrusted_labels_and_error_values(capsys):
    import mock_syn_blackhole as syn
    class PrivateError(RuntimeError):
        errno = "private-errno"
    syn.emit("marker", "failed", PrivateError("private-body"))
    with pytest.raises(ValueError):
        syn.emit("private-phase", "failed")
    public = capsys.readouterr().out
    assert "private" not in public and "PrivateError" not in public
    assert json.loads(public.removeprefix(syn.EVENT_PREFIX))["error_type"] == "OtherError"


@pytest.mark.parametrize("code,stderr,category", [
    (0, b"", "ready"), (1, b"", "marker_not_confirmed"),
    (127, b'exec: "test": executable file not found; private-token', "probe_executable_missing"),
    (1, b"Container private-container is not running", "container_not_running"),
    (126, b"private-body", "command_failed"),
])
def test_syn_readiness_retains_original_command_and_reports_only_safe_values(monkeypatch, code, stderr, category):
    import node_routing_checks as routing
    calls, progress = [], {}
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=code, stdout=b"private-stdout", stderr=stderr)
    monkeypatch.setattr(routing.subprocess, "run", run)
    assert routing.syn_listener_ready("fixture", progress) is (code == 0)
    assert progress == {"attempts": 1, "last_probe": {"returncode": code, "category": category}}
    assert calls == [(["docker", "exec", "fixture", "test", "-f", "/tmp/blackhole-ready"],
                      {"capture_output": True, "timeout": 10})]
    assert "private" not in json.dumps(progress)


def test_syn_readiness_timeout_is_not_hidden_or_retried(monkeypatch):
    import node_routing_checks as routing
    exc = subprocess.TimeoutExpired(["private-command"], 10, stderr=b"private-token")
    calls, progress = [], {}
    def run(*args, **kwargs):
        calls.append(args)
        raise exc
    monkeypatch.setattr(routing.subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        routing.syn_listener_ready("fixture", progress)
    assert caught.value is exc and len(calls) == 1
    assert progress["last_probe"] == {"returncode": None, "category": "command_timeout"}
    assert "private" not in json.dumps(progress)


def test_syn_probe_classifies_stdout_without_disclosing_it():
    import node_routing_checks as routing
    result = routing.syn_probe_result(SimpleNamespace(returncode=127, stderr=b"", stdout=
        b'OCI runtime exec failed: exec: "test": executable file not found in $PATH private-token'))
    assert result == {"returncode": 127, "category": "probe_executable_missing"}
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("admin", [False, True])
def test_syn_launch_only_grants_explicit_net_admin(admin):
    import node_routing_checks as routing
    args = routing.syn_fixture_args("fixture", "none", net_admin=admin)
    assert args[:6] == ["run", "-d", "--name", "fixture", "--network", "none"]
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert ("--cap-add" in args) is admin
    if admin:
        assert args[args.index("--cap-add") + 1] == "NET_ADMIN" and args.count("--cap-add") == 1
    assert args[args.index("--security-opt") + 1] == "no-new-privileges"
    assert args[args.index("-v") + 1] == f"{ROOT}/tests/e2e/mock_syn_blackhole.py:/fixture.py:ro"
    assert not any(value in args for value in ("--privileged", "--pid", "--env", "-p", "--device"))
    assert routing.syn_fixture_args("fixture", "none") == routing.syn_fixture_args("fixture", "none", net_admin=False)


@pytest.mark.parametrize("invalid", [None, "extra-cap", "privileged", "host-network", "ports", "mounts", "security"])
def test_syn_security_inspects_actual_flags_without_disclosing_config(monkeypatch, invalid):
    import node_routing_checks as routing
    data = {"add": ["CAP_NET_ADMIN"], "drop": ["ALL"], "privileged": False,
            "security": ["no-new-privileges"], "network": "none", "ports": {},
            "binds": [f"{ROOT}/tests/e2e/mock_syn_blackhole.py:/fixture.py:ro"], "Env": ["private-token"]}
    if invalid == "extra-cap":
        data["add"].append("CAP_SYS_ADMIN")
    elif invalid == "privileged":
        data["privileged"] = True
    elif invalid == "host-network":
        data["network"] = "host"
    elif invalid == "ports":
        data["ports"] = {"5001/tcp": [{"HostPort": "5001"}]}
    elif invalid == "mounts":
        data["binds"].append("/var/run/docker.sock:/var/run/docker.sock")
    elif invalid == "security":
        data["security"] = ["seccomp=unconfined"]
    monkeypatch.setattr(routing.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(data)))
    if invalid:
        with pytest.raises(AssertionError) as captured:
            routing.syn_fixture_security("fixture", "none", net_admin=True)
        assert "private" not in str(captured.value)
    else:
        result = routing.syn_fixture_security("fixture", "none", net_admin=True)
        assert result["net_admin"] is True and result["other_capabilities"] is False
        assert "private" not in json.dumps(result)


@pytest.mark.parametrize("control", ["eperm", "ready", "unrelated"])
@pytest.mark.parametrize("positive_ready", [False, True])
def test_syn_capability_ab_is_sequential_bounded_and_never_accepts_unrelated_failure(monkeypatch, control, positive_ready):
    import syn_capability_check as check
    image = "sha256:" + "a" * 64
    launches, removed = [], []
    current = {"admin": False}
    def output(*args):
        if args[0] == "run":
            launches.append(args)
            current["admin"] = "--cap-add" in args
            assert args[args.index("--network") + 1] == "none"
            return "container"
        return json.dumps(dict.fromkeys(("CapEff", "CapPrm", "CapBnd"), 4096 if current["admin"] else 0))
    def wait(probe, timeout):
        assert timeout == 10
        if not probe():
            raise TimeoutError
    def diagnostic(*args):
        return {"container": {"image_id": image, "exit_code": 1, "oom_killed": control == "unrelated"},
                "events": [{"phase": "filter", "status": "failed", "errno": 1}]}
    def run(args, **kwargs):
        if args[:3] == ["docker", "rm", "-f"]:
            removed.append(args[-1])
        return SimpleNamespace(returncode=1 if args[:2] == ["docker", "inspect"] else 0)
    monkeypatch.setattr(check, "output", output)
    monkeypatch.setattr(check, "wait_ready", wait)
    monkeypatch.setattr(check, "syn_listener_ready", lambda *a: positive_ready if current["admin"] else control == "ready")
    monkeypatch.setattr(check, "syn_fixture_diagnostic", diagnostic)
    monkeypatch.setattr(check, "syn_fixture_security", lambda *a, **k: {"net_admin": k["net_admin"]})
    monkeypatch.setattr(check.subprocess, "run", run)
    report = {}
    if control == "unrelated" or not positive_ready:
        with pytest.raises(AssertionError):
            check.check_capabilities(report)
        assert report["status"] == "failed"
    else:
        check.check_capabilities(report)
        assert report["status"] == "passed"
        assert report["cases"][1]["connect_timeout"] == "passed"
    assert len(launches) == len(removed) == (1 if control == "unrelated" else 2)
    assert all(row["cleanup_ok"] for row in report["cases"])
    if len(launches) == 2:
        assert launches[1][-3] == image
    assert "--cap-add" not in launches[0]


def test_syn_ab_precedes_model_build_and_saves_only_bounded_report():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    steps = workflow["jobs"]["ner-suites"]["steps"]
    names = [step["name"] for step in steps]
    assert names.index("Check isolated SYN fixture capability controls") < names.index("Build pinned Analyzer image")
    step = steps[names.index("Check isolated SYN fixture capability controls")]
    assert step["if"] == "matrix.variant == 'standard'"
    assert not step.get("continue-on-error")
    saved = steps[names.index("Save bounded SYN capability report")]
    assert saved["if"] == "always() && matrix.variant == 'standard'"
    assert saved["with"]["path"] == "tmp/syn-capability-ab.json"
    assert saved["with"]["retention-days"] == 7


def test_transport_grants_net_admin_only_at_the_explicit_syn_fixture_call():
    import ast
    tree = ast.parse((ROOT / "tests/e2e/node_routing_checks.py").read_text())
    scenario = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "check_node_responses")
    launches = [node for node in ast.walk(scenario) if isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name) and node.func.id == "syn_fixture_args"]
    assert len(launches) == 1 and ast.unparse(launches[0].args[0]) == "blackhole"
    assert next(item.value.value for item in launches[0].keywords if item.arg == "net_admin") is True
    checks = [node for node in ast.walk(scenario) if isinstance(node, ast.Call)
              and isinstance(node.func, ast.Name) and node.func.id == "syn_fixture_security"]
    assert len(checks) == 1 and ast.unparse(checks[0].args[0]) == "blackhole"
    assert sum(isinstance(node, ast.Constant) and node.value == "--cap-add" for node in ast.walk(tree)) == 1
    assert not any(isinstance(node, ast.Constant) and node.value in {"--privileged", "--pid=host"}
                   for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str))


@pytest.mark.parametrize("architecture", ["amd64", "arm64", "private-architecture"])
def test_syn_snapshot_is_bounded_and_does_not_publish_logs_or_env(monkeypatch, architecture):
    import node_routing_checks as routing
    identity = "sha256:" + "a" * 64
    events = [{"phase": "filter", "status": "failed", "error_type": "PermissionError", "errno": 13,
               "Authorization": "private-token"}] * 30
    raw = b"private-log\nSYN_FIXTURE broken private-body\n" + b"\n".join(
        (routing.EVENT_PREFIX + json.dumps(event)).encode() for event in events)
    calls = []
    def run(args, **kwargs):
        calls.append(args)
        if args[1] == "inspect":
            value = json.dumps({"running": False, "exit_code": 1, "oom_killed": False,
                                "image_id": identity, "Env": ["PASSWORD=private-token"]}).encode()
        elif args[1] == "image":
            value = json.dumps(architecture).encode()
        elif args[1] == "exec":
            value = b"1\n"
        else:
            value = raw
        return SimpleNamespace(returncode=0, stdout=value, stderr=b"private-stderr")
    monkeypatch.setattr(routing.subprocess, "run", run)
    report = routing.syn_fixture_diagnostic("fixture", {
        "attempts": 10, "private-key": "private-token",
        "last_probe": {"returncode": 127, "category": "probe_executable_missing", "stderr": "private-stderr"}})
    assert report["container"] == {"running": False, "exit_code": 1, "oom_killed": False, "image_id": identity}
    assert report["architecture"] == (architecture if architecture in {"amd64", "arm64"} else "unreported")
    assert report["marker_present"] is True
    assert report["readiness"]["last_probe"]["returncode"] == 127
    assert len(report["events"]) == 12 and report["events"][0] == {
        "phase": "filter", "status": "failed", "error_type": "PermissionError", "errno": 13}
    assert report["errors"] == [] and len(calls) == 4
    assert "private" not in json.dumps(report) and len(json.dumps(report)) < 4096


def test_syn_snapshot_partial_collection_does_not_raise_or_disclose_error(monkeypatch):
    import node_routing_checks as routing
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired("private-command", 10, stderr=b"private-token")
    monkeypatch.setattr(routing.subprocess, "run", run)
    result = routing.syn_fixture_diagnostic("fixture", {"attempts": "private-value", "last_probe": "private-token"})
    assert len(result["errors"]) == 3 and result["events"] == []
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("collection_fails", [False, True])
def test_syn_diagnostics_never_turn_readiness_timeout_into_success(monkeypatch, collection_fails, capsys):
    import node_routing_checks as routing
    exc, progress = TimeoutError("private-timeout"), {}
    def phase(report, _):
        report.update(phase="connect-timeout", status="running")
        raise exc
    def snapshot(*args):
        if collection_fails:
            raise RuntimeError("private-collection-error")
        return {"marker_present": True}
    monkeypatch.setattr(routing, "routing_phase", phase)
    monkeypatch.setattr(routing, "syn_fixture_diagnostic", snapshot)
    monkeypatch.setattr(routing.subprocess, "run", lambda *a, **k:
                        SimpleNamespace(stdout=b"", stderr=b"", returncode=0))
    with pytest.raises(TimeoutError) as caught:
        routing.check_node_responses(diagnostic=progress)
    assert caught.value is exc and progress["status"] == "failed"
    assert progress["syn_fixture"] == ({"diagnostic_status": "collection_failed"} if collection_fails else {"marker_present": True})
    public = json.dumps(progress) + capsys.readouterr().out
    assert "private-timeout" not in public and "private-collection-error" not in public


def test_node_routing_failure_identifies_command_line_without_changing_failure_or_cleanup(monkeypatch, tmp_path, capsys):
    import node_routing_checks as routing
    progress, commands, cleanup = {}, [], []
    exc = subprocess.CalledProcessError(125, ["docker", "run", "private-token"],
        output=b"private stdout", stderr=b"private-token: invalid endpoint settings: user specified IP address is supported only when connecting to networks with user configured subnets")
    def output(*args):
        commands.append(args)
        if args[0] == "run" and "--ip" in args:
            raise exc
        return ""
    def configure(name):
        commands.append(("configure-test-network", name))
        return ipaddress.IPv4Network("172.28.0.0/16")
    def run(args, **kwargs):
        cleanup.append(args)
        return SimpleNamespace(stdout=b"private log", stderr=b"", returncode=0)
    mkdtemp = routing.tempfile.mkdtemp
    def private_directory(*args, **kwargs):
        if kwargs.get("prefix") == "ru-node-routing-diagnostic-":
            kwargs["dir"] = tmp_path
        return mkdtemp(*args, **kwargs)
    monkeypatch.setattr(routing, "output", output)
    monkeypatch.setattr(routing, "configure_test_ipv4_subnet", configure)
    monkeypatch.setattr(routing.subprocess, "run", run)
    monkeypatch.setattr(routing.tempfile, "mkdtemp", private_directory)
    with pytest.raises(subprocess.CalledProcessError) as captured:
        routing.check_node_responses(diagnostic=progress)
    assert captured.value is exc
    assert progress["phase"] == "fixture-startup" and progress["returncode"] == 125
    assert progress["operation"] == "docker run"
    assert progress["stderr_classes"] == ["explicit_ip_requires_configured_subnet", "invalid_endpoint_settings"]
    origin = progress["origin"]
    assert origin["file"] == "node_routing_checks.py" and origin["function"] == "check_node_responses"
    line = (ROOT / "tests/e2e/node_routing_checks.py").read_text().splitlines()[origin["line"] - 1]
    assert 'output("run", "-d", "--name", client' in line
    assert [command[:2] for command in commands] == [
        ("network", "create"), ("network", "create"), ("network", "create"),
        ("configure-test-network", commands[3][1]), ("run", "-d"), ("run", "-d"), ("run", "-d")]
    assert sum(command[:3] == ["docker", "rm", "-f"] for command in cleanup) == 1
    assert sum(command[:3] == ["docker", "network", "rm"] for command in cleanup) == 3
    public = json.dumps(progress) + capsys.readouterr().out
    for secret in ("private-token", "private stdout", "private log"):
        assert secret not in public
    directory, = tmp_path.iterdir()
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "command.stderr").read_bytes() == exc.stderr


def test_node_routing_failure_details_survive_in_existing_topology_report(monkeypatch, tmp_path):
    import deployment_topology_gate as topology
    import triton_routing_checks as routing
    import analyzer_routing_checks as analyzer_routing
    import node_routing_checks as node_routing
    gate = Gate(tmp_path, images=dict(support.IMAGE_TAGS))
    exc = subprocess.CalledProcessError(125, ["docker", "run", "private-token"], stderr="private-body")
    diagnostic = node_routing.routing_failure("fixture-startup", exc)
    def fail(*, budget_probe, diagnostic):
        diagnostic.update(node_routing.routing_failure("fixture-startup", exc))
        raise exc
    monkeypatch.setattr(gate, "sample_memory", lambda: None)
    monkeypatch.setattr(gate, "capture_failure", lambda _: None)
    monkeypatch.setattr(topology, "image_id", lambda value: value)
    monkeypatch.setattr(topology, "identities", lambda images: {})
    monkeypatch.setattr(routing, "check_no_replay", lambda: {"ipv4_subnet": "172.28.0.0/16"})
    monkeypatch.setattr(analyzer_routing, "check_analyzer_responses", lambda: {"status": "passed"})
    monkeypatch.setattr(node_routing, "check_node_responses", fail)
    with pytest.raises(subprocess.CalledProcessError) as captured:
        gate.run()
    assert captured.value is exc and gate.result["node_routing"] == diagnostic
    assert gate.result["status"] == "failed" and gate.result["phase"] == "node-routing"
    report = tmp_path / "topologies.json"
    support.write_report(report, gate.result)
    assert json.loads(report.read_text())["node_routing"] == diagnostic
    assert "private" not in report.read_text()


@pytest.mark.parametrize("command", ["private-token", ["private-token"], ["docker", {"private": "token"}]])
def test_unrecognized_recovery_argv_and_invalid_returncode_are_not_serialized(command):
    import triton_routing_checks as routing
    result = routing._command_diagnostic(subprocess.CalledProcessError("private-returncode", command))
    assert result["operation"] == "unreported-command" and result["returncode"] is None
    assert "private" not in json.dumps(result)


def test_recovery_diagnostic_is_bounded_and_does_not_search_unbounded_stderr():
    import triton_routing_checks as routing
    stderr = "private-token" * 10000 + "address already in use"
    result = routing._command_diagnostic(subprocess.CalledProcessError(1, ["docker", "run"], stderr=stderr))
    assert result["stderr_classes"] == []
    stderr = "no such container; address already in use; permission denied; private-body" * 10000
    result = routing._command_diagnostic(subprocess.CalledProcessError(1, ["docker", "run"], stderr=stderr))
    assert result["stderr_classes"] == ["address_in_use", "container_missing", "permission_denied"]
    assert len(result["stderr_excerpt"]) <= 512
    assert len(json.dumps(result)) < 2048
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("exception", [AssertionError("private assertion"),
                                     subprocess.CalledProcessError(125, ["docker", "run", "private-token"], stderr="address already in use; private-body"),
                                     KeyboardInterrupt(), SystemExit(143)])
def test_recovery_substep_preserves_failure_or_interruption(exception, capsys):
    import triton_routing_checks as routing
    gate = SimpleNamespace(result={})
    with pytest.raises(type(exception)) as captured:
        with routing._recovery_step(gate, "reserve-old-address"):
            raise exception
    assert captured.value is exception
    row = gate.result["recovery_steps"][0]
    assert row["status"] == ("failed" if isinstance(exception, Exception) else "interrupted")
    assert row["error_type"] == type(exception).__name__
    assert "private" not in json.dumps(gate.result) + capsys.readouterr().out


def test_recovery_substep_reports_success_without_accepting_arbitrary_labels(capsys):
    import triton_routing_checks as routing
    gate = SimpleNamespace(result={})
    with routing._recovery_step(gate, "select-replicas"):
        pass
    assert gate.result["recovery_steps"] == [{"step": "select-replicas", "status": "passed"}]
    with pytest.raises(ValueError, match="Unknown"):
        with routing._recovery_step(gate, "private-token"):
            pytest.fail("Unexpected operation")
    assert "private" not in json.dumps(gate.result) + capsys.readouterr().out


@pytest.mark.parametrize("failure", [None, "reserve-old-address", "reject-mismatched-manifest"])
def test_recovery_substeps_do_not_change_commands_assertions_or_cleanup(monkeypatch, failure, capsys):
    import deployment_topology_gate as topology
    import triton_routing_checks as routing
    from deployment import DeploymentError

    calls = []
    original = [{"Id": str(i), "Config": {"Labels": {"com.docker.compose.service": "ner-triton"}},
                 "NetworkSettings": {"Networks": {"test-network": {"IPAddress": f"172.28.1.{i}"}}}}
                for i in (2, 3)]
    replacement = {"Id": "4", "Config": original[0]["Config"],
                   "NetworkSettings": {"Networks": {"test-network": {"IPAddress": "172.28.1.4"}}}}
    state = {"health": 0, "started": False}
    gate = SimpleNamespace(result={"checks": []}, project="test-recovery", url=lambda *a: "http://test")

    def health(*args):
        calls.append(("health", *args))
        state["health"] += 1
        if state["health"] in (1, 3) and failure != "reject-mismatched-manifest":
            raise DeploymentError("expected rejection")

    def start():
        calls.append(("start",))
        state["started"] = True

    ctx = SimpleNamespace(health=health, start=start,
                          containers=lambda: [original[1], replacement] if state["started"] else original)
    command_error = subprocess.CalledProcessError(125, ["docker", "run", "private-token"],
                                                 stderr="invalid endpoint settings: address already in use; private-body")

    def output(*args):
        calls.append(args)
        if failure == "reserve-old-address" and args[0] == "run":
            raise command_error
        return "test-output"

    monkeypatch.setattr(routing, "output", output)
    monkeypatch.setattr(routing.subprocess, "run", lambda args, **kw: calls.append(tuple(args)) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(topology, "request", lambda *a, **k: (200, "+79031234569"))
    monkeypatch.setattr(topology, "assert_request", lambda *a, **k: calls.append(("assert-restored", *a[1:])))
    if failure is not None:
        expected = subprocess.CalledProcessError if failure == "reserve-old-address" else AssertionError
        with pytest.raises(expected) as captured:
            routing.check_replica_recovery(gate, ctx, "private-virtual-key")
        if failure == "reserve-old-address":
            assert captured.value is command_error
        assert not state["started"] and gate.result["checks"] == []
        assert any(row["step"] == failure and row["status"] == "failed" for row in gate.result["recovery_steps"])
    else:
        routing.check_replica_recovery(gate, ctx, "private-virtual-key")
        assert all(row["status"] == "passed" for row in gate.result["recovery_steps"])
        assert gate.result["checks"][0] == {"check": "triton_replica_recovery", "status": "passed",
                                          "wrong_artifact_rejected": True, "stopped_replica_rejected": True,
                                          "client_attempt_statuses": [200], "replacement_new_ip": True}
    if failure == "reject-mismatched-manifest":
        assert len([call for call in calls if call[0] == "exec"]) == 2
        assert not any(call[0] == "stop" for call in calls)
    else:
        assert ("stop", "2") in calls and ("rm", "2") in calls
        assert ("run", "-d", "--name", "test-recovery-address-holder", "--network", "test-network", "--ip", "172.28.1.2",
                "python:3.12-slim", "sleep", "240") in calls
        assert calls[-1] == ("docker", "rm", "-f", "test-recovery-address-holder")
    assert "private" not in json.dumps(gate.result) + capsys.readouterr().out


def test_proxy_failure_does_not_skip_topologies(monkeypatch, tmp_path):
    import deployment_topology_gate as topology
    calls = []
    class FakeGate:
        def __init__(self, *a, **k):
            self.result = {"status": "running"}
        def run(self):
            calls.append("topologies")
            self.result["status"] = "passed"
    monkeypatch.setattr(topology, "Gate", FakeGate)
    monkeypatch.setattr(ner_integration, "image_id", lambda value: value)
    monkeypatch.setattr(ner_integration, "identities", lambda images: {"revision": "test"})
    monkeypatch.setattr(ner_integration, "build_images", lambda *a, **k: None)
    monkeypatch.setattr(ner_integration, "run_child", lambda *a, **k:
                        (_ for _ in ()).throw(RuntimeError("proxy failure")))
    with pytest.raises(RuntimeError):
        ner_integration.run("proxy", report_dir=tmp_path)
    assert calls == ["topologies"]
    report = json.loads((tmp_path / "integration-proxy.json").read_text())
    assert report["status"] == "failed"
    assert [item["status"] for item in report["checks"]] == ["failed", "passed"]
    assert json.loads((tmp_path / "topologies.json").read_text())["status"] == "passed"


def test_model_only_success_cannot_overwrite_a_failed_full_run(monkeypatch, tmp_path):
    aggregate = tmp_path / "integration-all.json"
    aggregate.write_text('{"status":"failed","suite":"all"}')
    monkeypatch.setattr(ner_integration, "image_id", lambda value: value)
    monkeypatch.setattr(ner_integration, "identities", lambda images: {"revision": "test"})
    monkeypatch.setattr(model_smoke, "run", lambda *a, **k: None)
    ner_integration.run("model", report_dir=tmp_path)
    assert json.loads(aggregate.read_text())["status"] == "failed"
    assert json.loads((tmp_path / "integration-model.json").read_text())["status"] == "passed"


def test_fixed_padding_fallback_model_run_does_not_overwrite_default_report(monkeypatch, tmp_path):
    default_report = tmp_path / "model.json"
    default_report.write_text('{"status":"passed","dynamic_padding_env":"1"}')
    written = []
    monkeypatch.setenv("PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING", "0")
    monkeypatch.setattr(ner_integration, "image_id", lambda value: value)
    monkeypatch.setattr(ner_integration, "identities", lambda images: {"revision": "test"})
    monkeypatch.setattr(model_smoke, "run", lambda _a, _t, path: written.append(path))
    ner_integration.run("model", report_dir=tmp_path)
    assert written == [tmp_path / "model-fixed.json"]
    assert json.loads(default_report.read_text())["dynamic_padding_env"] == "1"
    assert json.loads((tmp_path / "integration-model-fixed.json").read_text())["status"] == "passed"


def test_instruction_failure_does_not_skip_other_groups(monkeypatch, tmp_path):
    from tests.e2e import ner_instruction_checks as module
    calls = []
    monkeypatch.setattr(sys, "argv", ["instruction-checks"] + [
        item for name in ("analyzer", "proxy", "block-proxy", "capture")
        for item in ("--" + name + "-url", "http://test")])
    monkeypatch.setenv("NER_TEST_REPORT_DIR", str(tmp_path))
    monkeypatch.setenv("PRESIDIO_ANALYZER_BASE64_POLICY", "content")
    def fail(*args):
        raise AssertionError(("dialogue_role_which", "unchanged check"))
    monkeypatch.setattr(module, "check_dialogue_arguments", fail)
    monkeypatch.setattr(module, "check_instructions", lambda *a: calls.append("instructions"))
    monkeypatch.setattr(module, "check_names", lambda *a, **k: calls.append("names"))
    monkeypatch.setattr(module, "check_accepted_coverage", lambda *a: calls.append("accepted-coverage"))
    with pytest.raises(RuntimeError):
        module.main()
    assert calls == ["instructions", "names", "names", "names", "accepted-coverage"]
    report = json.loads((tmp_path / "instructions-content.json").read_text())
    assert report["status"] == "failed"
    assert report["checks"][0]["case_id"] == "dialogue_role_which"
    assert all(item["status"] == "passed" for item in report["checks"][1:])


def test_dkb_failure_does_not_skip_base64_boundary_checks(monkeypatch, tmp_path):
    import dkb_corpus_checks as module
    calls = []
    monkeypatch.setattr(sys, "argv", ["dkb-checks"] + [
        item for name in ("analyzer", "proxy", "block-proxy", "capture")
        for item in ("--" + name + "-url", "http://test")])
    monkeypatch.setenv("NER_TEST_REPORT_DIR", str(tmp_path))
    monkeypatch.setenv("PRESIDIO_ANALYZER_BASE64_POLICY", "logistic")
    monkeypatch.setattr(module, "check", lambda *a: (_ for _ in ()).throw(AssertionError("synthetic failure")))
    monkeypatch.setattr(module, "check_chunk_boundaries", lambda *a: calls.append("boundaries"))
    monkeypatch.setattr(module, "check_base64_policy", lambda *a: calls.append("base64"))
    with pytest.raises(RuntimeError):
        module.main()
    assert calls == ["boundaries", "base64"]
    report = json.loads((tmp_path / "dkb-logistic.json").read_text())
    assert [item["status"] for item in report["checks"]] == ["failed", "passed", "passed"]


def test_ner_ci_suites_are_independent_without_relaxing_either_gate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    suites = workflow["jobs"]["ner-suites"]
    assert suites["strategy"] == {
        "fail-fast": False,
        "matrix": {"variant": ["standard", "logistic", "dynamic-padding"]},
    }
    assert not suites.get("needs") and not suites.get("continue-on-error")
    steps = {step["name"]: step for step in suites["steps"]}
    for name in ("Build pinned Analyzer image", "Build matching Triton image"):
        assert not steps[name].get("if")
    for name, variant, command in (
        ("Run pinned model on isolated internal network", "standard", "make test-hf-model-run"),
        ("Run real Analyzer proxy flow", "standard", "make test-ner-proxy"),
        ("Run real Analyzer proxy flow with logistic Base64", "logistic", "bash tests/e2e/test_ner_proxy_flow.sh"),
        (
            "Run three-mode dynamic padding integration",
            "dynamic-padding",
            "python3 tests/e2e/dynamic_padding_checks.py --report tmp/ner-integration/dynamic-padding-modes.json",
        ),
    ):
        assert steps[name]["if"] == f"matrix.variant == '{variant}'"
        assert steps[name]["run"] == command
        assert not steps[name].get("continue-on-error")
    for build_name in (
        "Build static Analyzer image",
        "Build static Triton image",
        "Build static export validator image",
    ):
        assert steps[build_name]["if"] == "matrix.variant == 'dynamic-padding'"
        assert "NER_DYNAMIC_SEQUENCE=0" in steps[build_name]["with"]["build-args"]
    for build_name in (
        "Build dynamic Analyzer image",
        "Build dynamic Triton image",
        "Build dynamic export validator image",
    ):
        assert steps[build_name]["if"] == "matrix.variant == 'dynamic-padding'"
        assert "NER_DYNAMIC_SEQUENCE=1" in steps[build_name]["with"]["build-args"]
    run_env = steps["Run three-mode dynamic padding integration"]["env"]
    assert run_env["ANALYZER_IMAGE"] == "ru-llm-proxy-ner-tests:analyzer-static"
    assert run_env["NER_TEST_TRITON_IMAGE"] == "ru-llm-proxy-ner-tests:triton-static"
    report = steps["Save bounded test reports without credentials"]
    assert report["if"] == "always()"
    assert "${{ matrix.variant }}" in report["with"]["name"]
    assert report["with"]["path"] == "tmp/ner-integration/*.json"


@pytest.fixture
def dynamic_padding_mode_reports():
    from presidio.model_contract import DYNAMIC_PADDING_BUCKETS, SEQUENCE_LENGTH

    findings = {"short_identity": [["PERSON", 7, 18]]}
    smoke_findings = {"short": [["PERSON", 7, 18]]}

    def _mode(name, *, artifact_dyn, client_dyn, sha, sig, seqs, dims):
        return {
            "mode": name,
            "artifact_dynamic_sequence": artifact_dyn,
            "dynamic_padding": client_dyn,
            "onnx_sha256": sha,
            "triton_input_dims": [[dims]] * 3,
            "analysis_signature": sig,
            "window_edge_geometry": {
                "window_edge_text": {
                    "total_tokens": 603,
                    "window_0_end": 512,
                    "window_1_start": 448,
                    "entity_token_range": [511, 512],
                },
                "window_edge_json_args_note": {
                    "total_tokens": 603,
                    "window_0_end": 512,
                    "window_1_start": 448,
                    "entity_token_range": [511, 512],
                },
            },
            "smoke": {"sequence_lengths": seqs, "findings": smoke_findings},
            "analyze_findings": findings,
        }

    return {
        "static_fixed": _mode(
            "static_fixed",
            artifact_dyn=False,
            client_dyn=False,
            sha="a" * 64,
            sig="1" * 64,
            seqs=[SEQUENCE_LENGTH],
            dims=SEQUENCE_LENGTH,
        ),
        "dynamic_dynamic": _mode(
            "dynamic_dynamic",
            artifact_dyn=True,
            client_dyn=True,
            sha="b" * 64,
            sig="2" * 64,
            seqs=sorted({SEQUENCE_LENGTH, *(b for b in DYNAMIC_PADDING_BUCKETS if b <= SEQUENCE_LENGTH)}),
            dims=-1,
        ),
        "dynamic_fixed_fallback": _mode(
            "dynamic_fixed_fallback",
            artifact_dyn=True,
            client_dyn=False,
            sha="b" * 64,
            sig="3" * 64,
            seqs=[SEQUENCE_LENGTH],
            dims=-1,
        ),
    }


def test_dynamic_padding_matrix_checks_enforce_all_invariants(dynamic_padding_mode_reports):
    import dynamic_padding_checks as dpc
    from presidio.model_contract import SEQUENCE_LENGTH

    valid = dynamic_padding_mode_reports
    summary = dpc.verify_mode_matrix(valid)
    assert summary["parity_verified"] is True
    assert summary["distinct_cache_signatures"] == 3
    assert summary["reused_dynamic_onnx_sha256"] == "b" * 64

    # Must reject accidental fixed-only execution in dynamic mode.
    bad_seqs = {k: dict(v) for k, v in valid.items()}
    bad_seqs["dynamic_dynamic"] = dict(
        valid["dynamic_dynamic"],
        smoke={**valid["dynamic_dynamic"]["smoke"], "sequence_lengths": [SEQUENCE_LENGTH]},
    )
    with pytest.raises(AssertionError, match="expected sequence lengths"):
        dpc.verify_mode_matrix(bad_seqs)

    # Must reject identical cache signatures between dynamic and fixed fallback.
    bad_sig = {k: dict(v) for k, v in valid.items()}
    bad_sig["dynamic_fixed_fallback"] = dict(
        valid["dynamic_fixed_fallback"], analysis_signature="2" * 64
    )
    with pytest.raises(AssertionError, match="analysis_signature"):
        dpc.verify_mode_matrix(bad_sig)

    # Must reject different dynamic ONNX SHAs between dynamic and fallback.
    bad_sha = {k: dict(v) for k, v in valid.items()}
    bad_sha["dynamic_fixed_fallback"] = dict(
        valid["dynamic_fixed_fallback"], onnx_sha256="c" * 64
    )
    with pytest.raises(AssertionError, match="same dynamic ONNX"):
        dpc.verify_mode_matrix(bad_sha)

    # Must reject entity parity drift between modes.
    bad_parity = {k: dict(v) for k, v in valid.items()}
    bad_parity["dynamic_dynamic"] = dict(
        valid["dynamic_dynamic"], analyze_findings={"short_identity": [["PERSON", 7, 17]]}
    )
    with pytest.raises(AssertionError, match="Entity parity mismatch"):
        dpc.verify_mode_matrix(bad_parity)


def test_dynamic_padding_matrix_requires_every_bucket(dynamic_padding_mode_reports):
    import dynamic_padding_checks as dpc

    reports = dynamic_padding_mode_reports
    reports["dynamic_dynamic"]["smoke"]["sequence_lengths"].remove(128)
    with pytest.raises(AssertionError, match="expected sequence lengths"):
        dpc.verify_mode_matrix(reports)


def test_dynamic_padding_matrix_requires_distinct_fixed_signatures(dynamic_padding_mode_reports):
    import dynamic_padding_checks as dpc

    reports = dynamic_padding_mode_reports
    reports["dynamic_fixed_fallback"]["analysis_signature"] = reports["static_fixed"]["analysis_signature"]
    with pytest.raises(AssertionError, match="distinct analysis_signature"):
        dpc.verify_mode_matrix(reports)


def test_dynamic_padding_mask_chat_requires_exact_text_restoration(monkeypatch):
    import dynamic_padding_checks as dpc

    source_text = "Клиент Олег Волков, договор OV-2026/81."
    values = ("Олег Волков", "OV-2026/81")
    monkeypatch.setattr(dpc, "_reset_capture", lambda _url: None)
    monkeypatch.setattr(
        dpc,
        "_read_capture",
        lambda _url: {
            "provider_requests": 1,
            "provider_saw_canary": False,
            "provider_saw_pii_placeholder": True,
            "provider_captured_texts": [
                json.dumps(
                    {
                        "messages": [
                            {
                                "role": "user",
                                "content": "Клиент <PERSON_1>, договор <CONTRACT_NUMBER_1>.",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            ],
        },
    )

    # Exact match passes.
    monkeypatch.setattr(
        dpc,
        "_http_json",
        lambda *_a, **_k: (200, {"choices": [{"message": {"content": source_text}}]}),
    )
    dpc._check_mask_chat("http://mask", "http://cap", source_text, values)

    # Mutated surrounding text must fail even when protected values are present.
    corrupted = "Клиент Олег Волков, дог. OV-2026/81."
    monkeypatch.setattr(
        dpc,
        "_http_json",
        lambda *_a, **_k: (200, {"choices": [{"message": {"content": corrupted}}]}),
    )
    with pytest.raises(RuntimeError, match="exact original text"):
        dpc._check_mask_chat("http://mask", "http://cap", source_text, values)


@pytest.mark.parametrize(
    "error_body",
    [
        {"error": {"code": "pii_blocked"}},
        {"error": {"code": "422", "message": "Request contains personal data and was blocked by PII policy."}},
    ],
    ids=["structured-pii-code", "litellm-422-wrapper"],
)
def test_dynamic_padding_json_arguments_use_input_kind_and_tool_call_block(monkeypatch, error_body):
    import dynamic_padding_checks as dpc

    json_case = next(c for c in dpc.ANALYZE_CORPUS if c["id"] == "json_args")
    assert json_case["input_kind"] == "json_arguments"

    captured_analyze = {}

    def fake_analyze_http(method, url, payload=None, **_kwargs):
        captured_analyze.update(method=method, url=url, payload=payload)
        return 200, {"entities": [{"entity_type": "PERSON", "start": 10, "end": 21}]}

    monkeypatch.setattr(dpc, "_http_json", fake_analyze_http)
    spans = dpc._analyze_case(
        "http://analyzer", str(json_case["text"]), input_kind=str(json_case["input_kind"])
    )
    assert spans == [["PERSON", 10, 21]]
    assert captured_analyze["payload"]["input_kind"] == "json_arguments"

    # BLOCK for JSON tool arguments must send the exact same tool_calls payload and require 422 + 0 provider calls.
    captured_block = {}
    monkeypatch.setattr(dpc, "_reset_capture", lambda _url: None)
    monkeypatch.setattr(
        dpc,
        "_read_capture",
        lambda _url: {"provider_requests": 0, "provider_saw_canary": False},
    )

    def fake_block_http(method, url, payload=None, **_kwargs):
        captured_block.update(method=method, url=url, payload=payload)
        return 422, error_body

    monkeypatch.setattr(dpc, "_http_json", fake_block_http)
    dpc._check_block_json_tool_args("http://block", "http://cap")
    assert captured_block["payload"] == dpc._json_tool_call_payload()
    assert captured_block["payload"]["messages"][1]["tool_calls"][0]["function"]["name"] == "lookup_record"

    # Non-zero provider requests on BLOCK must fail.
    monkeypatch.setattr(
        dpc,
        "_read_capture",
        lambda _url: {"provider_requests": 1, "provider_saw_canary": False},
    )
    with pytest.raises(RuntimeError, match="reached provider"):
        dpc._check_block_json_tool_args("http://block", "http://cap")


def test_dynamic_padding_block_rejects_422_from_final_leak_policy(monkeypatch):
    import dynamic_padding_checks as dpc

    monkeypatch.setattr(dpc, "_reset_capture", lambda _url: None)
    monkeypatch.setattr(
        dpc,
        "_read_capture",
        lambda _url: {"provider_requests": 0, "provider_saw_canary": False},
    )
    monkeypatch.setattr(
        dpc,
        "_http_json",
        lambda *_a, **_k: (422, {"error": {"code": "final_payload_leak_check_blocked"}}),
    )
    with pytest.raises(RuntimeError, match="pii_blocked"):
        dpc._check_block_json_tool_args("http://block", "http://cap")


def test_dynamic_padding_x86_benchmark_helpers_and_manual_workflow():
    import importlib
    sys.path.insert(0, str(ROOT / "tests/load"))
    bench = importlib.import_module("dynamic_padding_ab_bench")

    # Triton Prometheus batch counters parsing
    metrics = (
        '# HELP nv_inference_count\n'
        'nv_inference_count{model="tiny2",version="1"} 420\n'
        'nv_inference_exec_count{model="tiny2",version="1"} 200\n'
        'nv_inference_count{model="other",version="1"} 999\n'
    )
    before = bench.parse_triton_batch_counters(metrics)
    assert before == (420.0, 200.0)
    assert bench.compute_avg_triton_batch((100.0, 50.0), (420.0, 200.0)) == 2.133
    assert bench.compute_avg_triton_batch((100.0, 50.0), (100.0, 50.0)) is None

    # Docker memory unit parsing
    assert bench._parse_docker_mem_to_mib("512MiB / 16GiB") == 512.0
    assert bench._parse_docker_mem_to_mib("1.5GiB / 16GiB") == 1536.0

    # Specific 503 failure class extraction must not lose failure_class behind generic code
    assert (
        bench.parse_503_failure_class(
            {"code": "required_ner_unavailable", "failure_class": "triton_overloaded"}, 503
        )
        == "required_ner_unavailable:triton_overloaded"
    )
    assert (
        bench.parse_503_failure_class(
            {"code": "required_ner_unavailable", "failure_class": "analysis_deadline_exceeded"}, 503
        )
        == "required_ner_unavailable:analysis_deadline_exceeded"
    )
    assert (
        bench.parse_503_failure_class(
            {"code": "analyzer_overloaded", "reason": "queue_full"}, 503
        )
        == "analyzer_overloaded:queue_full"
    )
    assert bench.parse_503_failure_class({"code": "analyzer_overloaded"}, 503) == "analyzer_overloaded"

    # Pre-benchmark runtime verification must reject mismatched mode/geometry/SHA
    dyn_spec = bench.VariantSpec("pr_dynamic", "a", "t", True, -1)
    good_identity = {"onnx_sha256": "c" * 64, "revision": "rev1"}
    good_health = {
        "ner_onnx_sha256": "c" * 64,
        "ner_dynamic_padding": True,
        "analysis_signature": "d" * 64,
    }
    bench.verify_variant_runtime(
        dyn_spec, identity=good_identity, triton_input_dims=[[-1]] * 3, health_info=good_health
    )
    with pytest.raises(RuntimeError, match="ner_dynamic_padding"):
        bench.verify_variant_runtime(
            dyn_spec,
            identity=good_identity,
            triton_input_dims=[[-1]] * 3,
            health_info={**good_health, "ner_dynamic_padding": False},
        )
    from presidio.model_contract import SEQUENCE_LENGTH
    with pytest.raises(RuntimeError, match="Triton input dims"):
        bench.verify_variant_runtime(
            dyn_spec,
            identity=good_identity,
            triton_input_dims=[[SEQUENCE_LENGTH]] * 3,
            health_info=good_health,
        )
    fixed_spec = bench.VariantSpec("main_fixed", "a", "t", False, SEQUENCE_LENGTH)
    with pytest.raises(RuntimeError, match="ner_dynamic_padding"):
        bench.verify_variant_runtime(
            fixed_spec,
            identity=good_identity,
            triton_input_dims=[[SEQUENCE_LENGTH]] * 3,
            health_info={**good_health, "ner_dynamic_padding": True},
        )

    # Simultaneous peak RAM must take max(a_t + t_t), NOT max(a) + max(t) across timestamps
    mem = bench.compute_profile_peak_memory([(400.0, 500.0), (250.0, 700.0)])
    assert mem == {"analyzer": 400.0, "triton": 700.0, "total": 950.0}

    # Under-load response completeness: incomplete 200 must NOT count as correct_200 / ok_under_60s
    samples = [
        {"status": 200, "seconds": 0.05, "correct": True},
        {"status": 200, "seconds": 0.08, "correct": False},
        {"status": 200, "seconds": 65.0, "correct": True},
        {"status": 503, "seconds": 0.2, "failure_class": "required_ner_unavailable:triton_overloaded", "correct": False},
    ]
    summary = bench.summarize_profile_samples(
        samples,
        elapsed_seconds=2.0,
        triton_avg_batch=1.8,
        peak_memory_mib=mem,
    )
    assert summary["ok_200"] == 3
    assert summary["correct_200"] == 2
    assert summary["invalid_200"] == 1
    assert summary["ok_under_60s"] == 1
    assert summary["ok_under_60s_pct"] == 25.0
    assert summary["status_503_classes"] == {"required_ner_unavailable:triton_overloaded": 1}
    assert summary["peak_memory_mib"]["total"] == 950.0

    # Expected value coverage check (must include PERSON, ORGANIZATION, and contract/login)
    prompt = bench.build_profile_texts("short", 1)[0]
    vals = bench.expected_values_for_text(prompt)
    assert len(vals) == 3
    assert any(org in vals for org in bench.BENCH_ORGS)
    assert bench.spans_cover_values(prompt, [], vals) is False
    full_spans = [
        ("PERSON", prompt.index(vals[0]), prompt.index(vals[0]) + len(vals[0])),
        ("ORGANIZATION", prompt.index(vals[1]), prompt.index(vals[1]) + len(vals[1])),
        ("CONTRACT_NUMBER", prompt.index(vals[2]), prompt.index(vals[2]) + len(vals[2])),
    ]
    assert bench.spans_cover_values(prompt, full_spans, vals) is True
    # Dropping organization span alone must mark response incomplete
    assert bench.spans_cover_values(prompt, [full_spans[0], full_spans[2]], vals) is False

    # Mixed warmup (5) and parity (15) slices must cover short, medium, and multi-window long inputs
    for slice_n in (5, 15):
        mixed_slice = bench.build_profile_texts("mixed", slice_n, seed=101)
        lengths = sorted(len(t) for t in mixed_slice)
        assert lengths[0] < 150 and lengths[-1] > 4000
        assert any(200 < length < 2000 for length in lengths)

    # Series aggregation + parity check + Markdown rendering
    def _vrun(name, rps, p95, parity):
        return {
            "variant": name,
            "model_identity": {"revision": "rev1", "onnx_sha256": "a" * 64},
            "analysis_signature": "b" * 64,
            "profiles": {
                "short_c1": {
                    "rps": rps,
                    "latency_ms": {"p50": 10.0, "p95": p95, "p99": p95 + 5.0, "max": p95 + 10.0},
                    "ok_under_60s_pct": 100.0,
                    "status_503_classes": {},
                    "triton_avg_batch": 1.5,
                    "peak_memory_mib": {"analyzer": 300.0, "triton": 600.0, "total": 900.0},
                }
            },
            "parity_findings": parity,
        }

    s1 = {
        "main_fixed": _vrun("main_fixed", 30.0, 40.0, [[("PERSON", 0, 5)]]),
        "pr_dynamic": _vrun("pr_dynamic", 120.0, 12.0, [[("PERSON", 0, 5)]]),
        "pr_fixed_fallback": _vrun("pr_fixed_fallback", 29.0, 41.0, [[("PERSON", 0, 5)]]),
    }
    s2 = {
        "main_fixed": _vrun("main_fixed", 32.0, 38.0, [[("PERSON", 0, 5)]]),
        "pr_dynamic": _vrun("pr_dynamic", 124.0, 10.0, [[("PERSON", 0, 5)]]),
        "pr_fixed_fallback": _vrun("pr_fixed_fallback", 31.0, 39.0, [[("PERSON", 0, 5)]]),
    }
    agg = bench.aggregate_series([s1, s2], ["short_c1"])
    assert agg["parity_ok"] is True
    assert agg["variants"]["pr_dynamic"]["profiles"]["short_c1"]["rps_mean"] == 122.0
    md = bench.render_markdown_summary(
        {
            "environment": {
                "machine": "x86_64",
                "processor": "x86_64",
                "cpu_count": 4,
                "series": 2,
                "triton_instances": 2,
                "analyzer_workers": 1,
                "concurrency_limit": 2,
                "queue_limit": 32,
            },
            "profile_names": ["short_c1"],
            "aggregated": agg,
        }
    )
    assert "main_fixed" in md and "pr_dynamic" in md and "pr_fixed_fallback" in md

    # Cross-model mode: verifies per-variant expected revision, CPU peak parsing, xlarge, and group parity
    assert bench._parse_docker_cpu_pct("184.50%") == 184.5
    assert bench._parse_docker_cpu_pct("bad") is None
    assert bench.compute_profile_peak_cpu([(40.0, 120.0), (25.0, 160.0)]) == {
        "analyzer": 40.0, "triton": 160.0, "total": 185.0
    }
    rev_spec = bench.VariantSpec("main_fixed", "a", "t", False, 386, expected_revision="rev_old")
    with pytest.raises(RuntimeError, match="expected model revision"):
        bench.verify_variant_runtime(
            rev_spec,
            identity={"onnx_sha256": "c" * 64, "revision": "rev_new"},
            triton_input_dims=[[386]] * 3,
            health_info={**good_health, "ner_dynamic_padding": False},
        )
    s_cross = {
        "main_fixed": _vrun("main_fixed", 25.0, 50.0, [[("PERSON", 0, 4)]]),
        "main_dynamic": _vrun("main_dynamic", 60.0, 20.0, [[("PERSON", 0, 4)]]),
        "pr_dynamic": _vrun("pr_dynamic", 110.0, 15.0, [[("PERSON", 0, 5)]]),
        "pr_fixed_fallback": _vrun("pr_fixed_fallback", 28.0, 48.0, [[("PERSON", 0, 5)]]),
    }
    agg_cross = bench.aggregate_series([s_cross], ["short_c1"], mode="cross-model")
    assert agg_cross["parity_ok"] is True
    assert agg_cross["parity_groups"] == {"pr": True, "main": True}
    assert len(bench.build_profile_texts("xlarge", 1)[0]) > 20000

    # Fixture tokenization length helpers
    from tests.e2e import dynamic_padding_checks as dpc_mod
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    import ner_protocol_checks as npc_mod
    fake_tok = lambda text: {"input_ids": text.split()}
    corpus_toks = dpc_mod.measure_corpus_token_counts(fake_tok)
    assert "bucket_386" in corpus_toks and "window_edge_text" in corpus_toks
    assert "window_edge_json_args" in corpus_toks
    assert corpus_toks["window_edge_text"] > 400
    profile_toks = bench.measure_profile_token_counts(fake_tok)
    assert profile_toks["xlarge"]["max_tokens"] > profile_toks["long"]["max_tokens"] > profile_toks["short"]["max_tokens"]
    proto_toks = npc_mod.measure_window_fixture_tokens(fake_tok, max_content_tokens=400)
    assert "window_numbered_insert" in proto_toks

    # Workflow manual gate check (must never trigger on pull_request/push)
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    x86_job = workflow["jobs"]["x86-benchmark"]
    assert "workflow_dispatch" in x86_job["if"] and "run_x86_benchmark" in x86_job["if"]
    assert "x86-benchmark" not in workflow["jobs"]["real-model-integration"]["needs"]
    dispatch_inputs = workflow[True]["workflow_dispatch"]["inputs"]
    assert dispatch_inputs["base_ref"]["default"] == ""
    assert dispatch_inputs["benchmark_mode"]["default"] == "padding"
    assert set(dispatch_inputs["benchmark_mode"]["options"]) == {"padding", "cross-model"}
    bench_steps = {step["name"]: step for step in x86_job["steps"]}
    assert bench_steps["Check out base ref for paired comparison"]["if"] == "inputs.base_ref != ''"
    for step_name in ("Build main fixed Analyzer image", "Build main fixed Triton image"):
        step_with = bench_steps[step_name]["with"]
        assert "NER_DYNAMIC_SEQUENCE=0" in step_with["build-args"]
        assert "'.'" in step_with["context"] and "'./presidio/Dockerfile'" in step_with["file"]
    run_bench_script = bench_steps["Run paired 3-mode x86 benchmark"]["run"]
    assert "--main-contract-root ./base-main" in run_bench_script


def test_cross_model_identities_validates_against_base_contract_root(monkeypatch, tmp_path):
    """Cross-model benchmark must validate main images against base checkout's own contract."""
    import shutil
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    sys.path.insert(0, str(ROOT / "tests/load"))
    import ner_test_support as support
    import dynamic_padding_ab_bench as bench

    # Build an isolated synthetic base checkout with W=384 / seq_len=386 and a distinct revision.
    base_root = tmp_path / "base-main"
    base_presidio = base_root / "presidio"
    base_presidio.mkdir(parents=True)
    for fname in ("model_artifact.py", "onnx_artifact.py"):
        shutil.copy2(ROOT / "presidio" / fname, base_presidio / fname)
    base_rev = "1" * 40
    contract_src = (ROOT / "presidio/model_contract.py").read_text(encoding="utf-8")
    manifest = json.loads((ROOT / "presidio/model_manifest.json").read_text(encoding="utf-8"))
    contract_src = contract_src.replace(manifest["revision"], base_rev)
    contract_src = contract_src.replace("SEQUENCE_LENGTH = 514", "SEQUENCE_LENGTH = 386")
    (base_presidio / "model_contract.py").write_text(contract_src, encoding="utf-8")
    manifest["revision"] = base_rev
    (base_presidio / "model_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    hashes = {f["path"]: f["sha256"] for f in manifest["files"]}
    from presidio.model_contract import MODEL_VARIANT
    from presidio.onnx_artifact import label_digest
    export_payload = {
        "schema_version": 2,
        "model_profile": "tiny2",
        "precision": "fp32",
        "source_model_id": manifest["model_id"],
        "source_revision": base_rev,
        "source_variant": MODEL_VARIANT,
        "opset": 17,
        "sequence_length": 386,
        "max_batch_size": 32,
        "input_names": ["input_ids", "attention_mask", "token_type_ids"],
        "label_contract_sha256": label_digest(),
        "onnx_sha256": "a" * 64,
        "source_model_sha256": hashes["model.safetensors"],
        "tokenizer_sha256": hashes["tokenizer.json"],
        "source_files": manifest["files"],
        "versions": {
            "python": "3.12", "torch": "2.6", "transformers": "4.49",
            "onnx": "1.17", "onnxruntime": "1.20", "tokenizers": "0.21",
        },
    }
    triton_identity = {
        "model_id": manifest["model_id"],
        "revision": base_rev,
        "onnx_sha256": "a" * 64,
    }

    def fake_probe(image, *cmd, entrypoint=None):
        payload = triton_identity if entrypoint == "python3" else export_payload
        return SimpleNamespace(stdout=json.dumps(payload))

    monkeypatch.setattr(support, "offline_probe", fake_probe)

    # Against PR checkout ROOT, base export must be rejected (wrong revision & sequence_length=386 != 514)
    with pytest.raises(Exception):
        support.identities({"presidio-analyzer": "img-a", "ner-triton": "img-t"}, contract_root=ROOT)

    # Against base_root's own contract, validation must succeed and return base_rev identity
    got = support.identities({"presidio-analyzer": "img-a", "ner-triton": "img-t"}, contract_root=base_root)
    assert got == triton_identity

    # Verify _run_variant_series forwards spec.contract_root to identities()
    seen_roots = []
    monkeypatch.setattr(bench, "image_id", lambda tag: f"sha256:{'b' * 64}")
    def fake_identities(images, *, contract_root=bench.ROOT):
        seen_roots.append(contract_root)
        return triton_identity
    monkeypatch.setattr(bench, "identities", fake_identities)
    monkeypatch.setattr(
        bench, "_run_profile_isolated",
        lambda *a, **kw: ({"rps": 1.0}, {"analysis_signature": "c" * 64, "ner_dynamic_padding": False}, [[386]] * 3, []),
    )
    spec = bench.VariantSpec("main_fixed", "a", "t", False, 386, expected_revision=base_rev, contract_root=base_root)
    bench._run_variant_series(
        spec,
        (bench.ProfileSpec("short_c1", 1, 1, "short"),),
        nginx_image="nginx", analyzer_port=15101, triton_instances=1, analyzer_workers=1,
        concurrency_limit=1, queue_limit=4, triton_cpus=None, analyzer_cpus=None, parity_texts=[],
    )
    assert seen_roots == [base_root]


def test_window_edge_note_straddles_window_0_boundary():
    """WINDOW_EDGE_NOTE must place Марина Орлова right across Window 0's end_token=512 cut."""
    import re
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    import dynamic_padding_checks as dpc

    def word_tok(text: str) -> dict:
        spans = [(m.start(), m.end()) for m in re.finditer(r"[^\s,./-]+|[,./-]", text)]
        return {"input_ids": list(range(len(spans))), "offset_mapping": spans}

    geom = dpc.verify_window_edge_geometry(word_tok)
    assert geom["window_0_end"] == 512
    assert geom["entity_token_range"][0] < 512 <= geom["entity_token_range"][1]


def test_dynamic_padding_matrix_and_image_probe_enforce_window_edge_geometry(
    monkeypatch, dynamic_padding_mode_reports
):
    """CI mode matrix and image probe must reject missing or non-straddling window-edge geometry."""
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    import dynamic_padding_checks as dpc

    bad_geom = {k: dict(v) for k, v in dynamic_padding_mode_reports.items()}
    bad_geom["dynamic_dynamic"] = dict(
        bad_geom["dynamic_dynamic"],
        window_edge_geometry={
            "window_edge_text": {
                "total_tokens": 603,
                "window_0_end": 510,
                "window_1_start": 446,
                "entity_token_range": [513, 514],
            },
            "window_edge_json_args_note": {
                "total_tokens": 603,
                "window_0_end": 510,
                "window_1_start": 446,
                "entity_token_range": [513, 514],
            },
        },
    )
    with pytest.raises(AssertionError, match="window_edge_geometry invalid"):
        dpc.verify_mode_matrix(bad_geom)

    captured = {}

    def fake_probe(image, *cmd):
        captured["image"] = image
        captured["cmd"] = cmd
        return SimpleNamespace(
            stdout=json.dumps(
                {
                    "window_edge_text": {
                        "total_tokens": 603,
                        "window_0_end": 512,
                        "window_1_start": 448,
                        "entity_token_range": [511, 512],
                    },
                    "window_edge_json_args_note": {
                        "total_tokens": 603,
                        "window_0_end": 512,
                        "window_1_start": 448,
                        "entity_token_range": [511, 512],
                    },
                }
            )
        )

    monkeypatch.setattr(dpc, "offline_probe", fake_probe)
    out = dpc.verify_window_edge_in_image("img-analyzer")
    assert captured["image"] == "img-analyzer"
    payload = json.loads(captured["cmd"][-1])
    assert payload["texts"]["window_edge_text"] == dpc.WINDOW_EDGE_NOTE
    assert payload["texts"]["window_edge_json_args_note"] == dpc.WINDOW_EDGE_TOOL_ARGS["note"]
    assert out["window_edge_text"]["entity_token_range"] == [511, 512]


@pytest.mark.parametrize(
    "bench_mode,include_main_dynamic,base_ref,expected_rc",
    [
        ("padding", "false", "", 0),
        ("padding", "true", "", 1),
        ("padding", "true", "main", 0),
        ("cross-model", "false", "", 1),
        ("cross-model", "true", "", 1),
        ("cross-model", "false", "main", 0),
        ("cross-model", "true", "main", 0),
    ],
)
def test_x86_benchmark_workflow_validates_base_ref_and_main_dynamic_combinations(
    bench_mode, include_main_dynamic, base_ref, expected_rc
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    x86_steps = {step["name"]: step for step in workflow["jobs"]["x86-benchmark"]["steps"]}
    validate_step = x86_steps["Validate benchmark inputs"]
    result = subprocess.run(
        ["bash", "-e", "-c", validate_step["run"]],
        env={
            **os.environ,
            "BENCH_MODE": bench_mode,
            "INCLUDE_MAIN_DYNAMIC": include_main_dynamic,
            "BASE_REF": base_ref,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected_rc, result.stderr
    run_script = x86_steps["Run paired 3-mode x86 benchmark"]["run"]
    assert '[ "$INCLUDE_MAIN_DYNAMIC" = "true" ] && [ -n "$BASE_REF" ]' in run_script


def test_upgrade_rollback_rehearsal_helpers_and_manual_workflow():
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    import upgrade_rollback_rehearsal as reh

    text = reh.SHORT_PROBE
    ents = [
        {"entity_type": "PERSON", "start": text.index("Олег Волков"), "end": text.index("Олег Волков") + len("Олег Волков")},
        {"entity_type": "ORGANIZATION", "start": text.index("ООО Север"), "end": text.index("ООО Север") + len("ООО Север")},
        {"entity_type": "CONTRACT_NUMBER", "start": text.index("OV-2026/81"), "end": text.index("OV-2026/81") + len("OV-2026/81")},
    ]
    assert reh.spans_cover_values(text, ents, reh.SHORT_VALUES) is True
    assert reh.spans_cover_values(text, ents[:2], reh.SHORT_VALUES) is False

    sha = "a" * 64
    sig = "b" * 64
    assert reh._verify_health_contract(
        {"ner_onnx_sha256": sha, "ner_dynamic_padding": True, "analysis_signature": sig},
        expected_sha=sha, expected_dynamic=True, label="ok",
    ) == sig
    with pytest.raises(RuntimeError, match="ner_onnx_sha256"):
        reh._verify_health_contract(
            {"ner_onnx_sha256": "c" * 64, "ner_dynamic_padding": True, "analysis_signature": sig},
            expected_sha=sha, expected_dynamic=True, label="bad_sha",
        )
    md = reh.render_markdown({
        "status": "passed",
        "main_identity": {"revision": "1" * 40, "onnx_sha256": "a" * 64},
        "pr_identity": {"revision": "2" * 40, "onnx_sha256": "b" * 64},
        "single_node": {"topology": "single_node", "phases": {"old_release": {"status": "passed", "redis_marker": "preserved"}}},
        "ab_two_node": {"topology": "ab_two_node", "phases": {"ab_full_rollback": {"status": "passed", "redis_marker": "preserved"}}},
    })
    assert "single_node" in md and "ab_two_node" in md and "preserved" in md

    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    job = workflow["jobs"]["upgrade-rollback-rehearsal"]
    assert "workflow_dispatch" in job["if"] and "run_upgrade_rehearsal" in job["if"]
    assert "upgrade-rollback-rehearsal" not in workflow["jobs"]["real-model-integration"]["needs"]

    # Fail-closed contract verification must require specific Analyzer<->Triton contract mismatch,
    # rejecting OOM, arbitrary crashes, and unrelated NERConfigurationError causes (e.g. tokenizer vocab).
    ok_abort = reh.verify_fail_closed_contract_error(
        "startup_abort",
        exit_code=3,
        logs="Traceback...\nNERConfigurationError: Triton identity does not match the trusted artifact",
    )
    assert ok_abort["contract_error_verified"] is True
    assert ok_abort["matched_error"] == "NERConfigurationError: Triton identity does not match the trusted artifact"
    ok_tensor = reh.verify_fail_closed_contract_error(
        "startup_abort",
        exit_code=3,
        logs="NERConfigurationError: Triton tensor contract is invalid",
    )
    assert ok_tensor["contract_error_verified"] is True
    ok_http = reh.verify_fail_closed_contract_error(
        "http_503",
        health_body={"ner_failure_class": "triton_contract_invalid"},
    )
    assert ok_http["contract_error_verified"] is True
    with pytest.raises(RuntimeError, match="OOM/SIGKILL"):
        reh.verify_fail_closed_contract_error("startup_abort", exit_code=137, logs="Killed")
    # Real Analyzer container logs suppress inner traceback (`raise RuntimeError(...) from None`),
    # so rehearsal verifies BOTH the main process failure phase AND the live TritonModel contract probe.
    ok_probed = reh.verify_fail_closed_contract_error(
        "startup_abort",
        exit_code=3,
        logs='CRITICAL: {"event": "presidio_ner_startup_failed", "failure_class": "triton_load_failed", "phase": "triton_loading"}\nRuntimeError: Refusing to start Presidio Analyzer.',
        contract_probe={
            "error_type": "NERConfigurationError",
            "message": "Triton identity does not match the trusted artifact",
        },
    )
    assert ok_probed["contract_error_verified"] is True
    assert ok_probed["main_failure_phase"] == "triton_loading"
    assert ok_probed["matched_error"] == "NERConfigurationError: Triton identity does not match the trusted artifact"
    # Reject when main Analyzer actually died on local artifact/manifest check even if probe reports Triton mismatch.
    with pytest.raises(RuntimeError, match="instead of a Triton loading/contract stage"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs='CRITICAL: {"event": "presidio_ner_startup_failed", "failure_class": "artifact_invalid", "phase": "artifact_verification"}',
            contract_probe={
                "error_type": "NERConfigurationError",
                "message": "Triton identity does not match the trusted artifact",
            },
        )
    with pytest.raises(RuntimeError, match="instead of a Triton loading/contract stage"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs='CRITICAL: {"event": "presidio_ner_startup_failed", "failure_class": "manifest_contract_invalid", "phase": "model_validation"}',
            contract_probe={
                "error_type": "NERConfigurationError",
                "message": "Triton identity does not match the trusted artifact",
            },
        )
    with pytest.raises(RuntimeError, match="unrelated reason"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs='CRITICAL: {"event": "presidio_ner_startup_failed", "failure_class": "triton_load_failed", "phase": "triton_loading"}',
            contract_probe={
                "error_type": "NERConfigurationError",
                "message": "Dynamic padding requires an ONNX export with dynamic sequence axis",
            },
        )
    with pytest.raises(RuntimeError, match="without NER startup refusal"):
        reh.verify_fail_closed_contract_error("startup_abort", exit_code=1, logs="MemoryError")
    with pytest.raises(RuntimeError, match="unrelated reason"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs="NERConfigurationError: Tokenizer vocabulary does not match model config",
        )
    with pytest.raises(RuntimeError, match="unrelated reason"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs="NERConfigurationError: local NER model identity does not match code",
        )
    with pytest.raises(RuntimeError, match="unrelated reason"):
        reh.verify_fail_closed_contract_error(
            "startup_abort",
            exit_code=3,
            logs="NERConfigurationError: Dynamic padding requires an ONNX export with dynamic sequence axis",
        )
    with pytest.raises(RuntimeError, match="Triton contract mismatch failure class"):
        reh.verify_fail_closed_contract_error(
            "http_503", health_body={"ner_failure_class": "triton_unavailable"}
        )
    with pytest.raises(RuntimeError, match="Triton contract mismatch failure class"):
        reh.verify_fail_closed_contract_error(
            "http_503", health_body={"ner_failure_class": "ner_configuration_error"}
        )

    # Rehearsal must test both incompatible pairs and never claim cache_isolated on mixed A+B pool.
    rehearsal_src = (ROOT / "tests/e2e/upgrade_rollback_rehearsal.py").read_text()
    assert "mixed_old_triton_new_analyzer" in rehearsal_src
    assert "mixed_new_triton_old_analyzer" in rehearsal_src
    assert "cache_isolated" not in rehearsal_src
    assert "signatures_match_before_traffic" in rehearsal_src


@pytest.mark.parametrize("status,expected", [
    ("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 1), ("", 1),
])
def test_ner_ci_preserves_required_gate_and_only_passes_success(status, expected):
    workflow = yaml.safe_load((ROOT / ".github/workflows/ner-model-integration.yml").read_text())
    aggregate = workflow["jobs"]["real-model-integration"]
    assert aggregate["needs"] == ["ner-suites"]
    assert aggregate["if"] == "always()"
    step, = aggregate["steps"]
    assert step["env"] == {"NER_SUITES_RESULT": "${{ needs.ner-suites.result }}"}
    result = subprocess.run(["bash", "-c", step["run"]],
                            env={**os.environ, "NER_SUITES_RESULT": status}, capture_output=True)
    assert result.returncode == expected


@pytest.mark.parametrize("target,suite,build", [
    ("test-hf-model", "model", True), ("test-hf-model-run", "model", False),
    ("test-ner-proxy", "proxy", False), ("test-ner-integration", "all", True),
])
def test_existing_make_commands_dispatch_without_docker(target, suite, build):
    result = subprocess.run(["make", "-n", target, "PYTHON_LOCAL=python3"], cwd=ROOT,
                            env={k: v for k, v in os.environ.items() if k not in {
                                "MAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES"}},
                            text=True, capture_output=True, check=True)
    command = next(line for line in result.stdout.splitlines() if "ner_integration.py " in line)
    assert f"ner_integration.py {suite} " in command
    assert ("--build-model" in command) == build
    assert "docker compose" not in result.stdout


def test_mask_and_analyze_completeness_checks_reject_partial_and_repeated_leaks():
    """Negative and positive tests proving completeness checks catch single-char, repeat, and JSON leaks."""
    sys.path.insert(0, str(ROOT / "tests/e2e"))
    import dynamic_padding_checks as dpc

    text = "Учётная запись: иван.петров."
    val = "иван.петров"
    start = text.index(val)
    end = start + len(val)
    expected = dpc.expected_spans_for_values(text, (val,), entity_type="LOGIN")

    # Positive: exact single span and 4 adjacent masks covering every significant char.
    dpc.verify_analyze_spans(
        text,
        [["LOGIN", start, end]],
        expected,
        allowed_entity_types={"LOGIN"},
        require_typed=True,
        exact_matches=(("LOGIN", start, end),),
    )
    dpc.verify_analyze_spans(
        text,
        [
            ["PERSON", start, start + 4],
            ["LOGIN", start + 4, start + 5],
            ["PERSON", start + 5, end],
        ],
        expected,
    )

    # Negative analyze: missing first char, missing last char, missing middle dot, overlap, wrong class.
    with pytest.raises(RuntimeError, match="incomplete coverage"):
        dpc.verify_analyze_spans(text, [["LOGIN", start + 1, end]], expected)
    with pytest.raises(RuntimeError, match="incomplete coverage"):
        dpc.verify_analyze_spans(text, [["LOGIN", start, end - 1]], expected)
    with pytest.raises(RuntimeError, match="incomplete coverage"):
        dpc.verify_analyze_spans(
            text,
            [["PERSON", start, start + 4], ["PERSON", start + 5, end]],
            expected,
        )
    with pytest.raises(RuntimeError, match="overlapping spans"):
        dpc.verify_analyze_spans(
            text,
            [["LOGIN", start, start + 6], ["PERSON", start + 4, end]],
            expected,
        )
    with pytest.raises(RuntimeError, match="unexpected entity_type"):
        dpc.verify_analyze_spans(
            text,
            [["PERSON", start, end]],
            expected,
            allowed_entity_types={"LOGIN"},
        )
    with pytest.raises(RuntimeError, match="incomplete typed coverage"):
        dpc.verify_analyze_spans(
            text,
            [["PERSON", start, end]],
            expected,
            require_typed=True,
        )

    # Positive provider text: single placeholder, adjacent placeholders, whitespace-split multiword name.
    dpc.verify_masked_provider_text(text, "Учётная запись: <LOGIN_1>.", (val,))
    dpc.verify_masked_provider_text(
        text,
        "Учётная запись: <PERSON_1><PERSON_2><PERSON_3><PERSON_4>",
        (val,),
    )
    dpc.verify_masked_provider_text(
        "Клиент Олег Волков подписал договор.",
        "Клиент <PERSON_1> <PERSON_2> подписал договор.",
        ("Олег Волков",),
    )

    # Negative provider text: open first char, open last char, open middle char, 511-repeat tail leak.
    for leaked in (
        "Учётная запись: и<LOGIN_1>.",
        "Учётная запись: <LOGIN_1>в.",
        "Учётная запись: <PERSON_1>.<PERSON_2>.",
        "Учётная запись: <PERSON_1>ван.петров.",
        "Учётная запись: иван.петров.",
    ):
        with pytest.raises(RuntimeError):
            dpc.verify_masked_provider_text(text, leaked, (val,))

    # Negative: missed one of multiple distinct values.
    multi = "Клиент Олег Волков, логин=oleg.volkov."
    with pytest.raises(RuntimeError):
        dpc.verify_masked_provider_text(
            multi,
            "Клиент <PERSON_1>, логин=oleg.volkov.",
            ("Олег Волков", "oleg.volkov"),
        )

    # Negative vs positive: repeated occurrences of the same value.
    rep = "Учётная запись: иван.петров; повтор: иван.петров."
    dpc.verify_masked_provider_text(
        rep,
        "Учётная запись: <LOGIN_1>; повтор: <LOGIN_1>.",
        (val,),
    )
    with pytest.raises(RuntimeError):
        dpc.verify_masked_provider_text(
            rep,
            "Учётная запись: <LOGIN_1>; повтор: иван.петров.",
            (val,),
        )

    # Negative: exposed character repeated later in text must NOT be bound to the later occurrence
    # (both in plain text and in JSON, with and without replacement_spans).
    tricky = "Учётная запись: иван.петров, тест: в и Олег Волков."
    tricky_vals = ("иван.петров", "Олег Волков")
    tricky_leaked = "Учётная запись: <PERSON_1>в<PERSON_2>."
    with pytest.raises(RuntimeError, match="ambiguous|exposed"):
        dpc.verify_masked_provider_text(tricky, tricky_leaked, tricky_vals)
    tricky_spans = [
        ["LOGIN", tricky.index("иван.петров"), tricky.index("иван.петров") + len("иван.петров")],
        ["PERSON", tricky.index("Олег Волков"), tricky.index("Олег Волков") + len("Олег Волков")],
    ]
    dpc.verify_masked_provider_text(
        tricky,
        "Учётная запись: <LOGIN_1>, тест: в и <PERSON_1>.",
        tricky_vals,
        replacement_spans=tricky_spans,
    )
    with pytest.raises(RuntimeError, match="anchored replacement spans"):
        dpc.verify_masked_provider_text(
            tricky,
            tricky_leaked,
            tricky_vals,
            replacement_spans=tricky_spans,
        )
    tricky_json_orig = {"note": tricky, "count": 42}
    tricky_json_leaked = json.dumps({"note": tricky_leaked, "count": 42}, ensure_ascii=False)
    tricky_json_raw = json.dumps(tricky_json_orig, ensure_ascii=False)
    tricky_json_spans = [
        ["LOGIN", tricky_json_raw.index("иван.петров"), tricky_json_raw.index("иван.петров") + len("иван.петров")],
        ["PERSON", tricky_json_raw.index("Олег Волков"), tricky_json_raw.index("Олег Волков") + len("Олег Волков")],
    ]
    with pytest.raises(RuntimeError, match="ambiguous|exposed"):
        dpc.verify_masked_json_tool_args(tricky_json_orig, tricky_json_leaked, {"note": tricky_vals})
    with pytest.raises(RuntimeError, match="anchored replacement spans"):
        dpc.verify_masked_json_tool_args(
            tricky_json_orig,
            tricky_json_leaked,
            {"note": tricky_vals},
            replacement_spans=tricky_json_spans,
        )
    dpc.verify_masked_json_tool_args(
        tricky_json_orig,
        json.dumps({"note": "Учётная запись: <LOGIN_1>, тест: в и <PERSON_1>.", "count": 42}, ensure_ascii=False),
        {"note": tricky_vals},
        replacement_spans=tricky_json_spans,
    )

    # JSON tool args: must fail if provider saw partial value even when restored JSON matches exact original.
    orig_args = {"note": text, "count": 42}
    protected_fields = {"note": (val,)}
    dpc.verify_masked_json_tool_args(
        orig_args,
        json.dumps({"note": "Учётная запись: <LOGIN_1>.", "count": 42}, ensure_ascii=False),
        protected_fields,
    )
    with pytest.raises(RuntimeError):
        dpc.verify_masked_json_tool_args(
            orig_args,
            json.dumps({"note": "Учётная запись: <PERSON_1>ван.петров.", "count": 42}, ensure_ascii=False),
            protected_fields,
        )
    with pytest.raises(RuntimeError, match="changed type"):
        dpc.verify_masked_json_tool_args(
            orig_args,
            json.dumps({"note": "Учётная запись: <LOGIN_1>.", "count": "42"}, ensure_ascii=False),
            protected_fields,
        )

    # BLOCK checks: must require 422 pii_blocked, zero leaks, zero provider requests.
    ok_body = {"error": {"code": "pii_blocked", "message": "Request blocked by PII policy"}}
    ok_cap = {"provider_requests": 0, "provider_saw_canary": False, "provider_captured_texts": []}
    dpc.verify_block_response(422, ok_body, ok_cap, (val,))
    with pytest.raises(RuntimeError, match="expected 422"):
        dpc.verify_block_response(200, ok_body, ok_cap, (val,))
    with pytest.raises(RuntimeError, match="reached provider"):
        dpc.verify_block_response(422, ok_body, {**ok_cap, "provider_requests": 1}, (val,))
    with pytest.raises(RuntimeError, match="leaked"):
        dpc.verify_block_response(
            422,
            {"error": {"code": "pii_blocked", "message": "blocked иван.петров"}},
            ok_cap,
            (val,),
        )


def test_pinned_tokenizer_probes_record_protocol_and_benchmark_token_counts(monkeypatch):
    """Protocol checks and benchmark reports must measure prompt token lengths via pinned image tokenizer."""
    import importlib

    sys.path.insert(0, str(ROOT / "tests/e2e"))
    sys.path.insert(0, str(ROOT / "tests/load"))
    import ner_protocol_checks as npc
    bench = importlib.import_module("dynamic_padding_ab_bench")

    # Protocol fixture image probe: passes when all fixtures exceed MAX_CONTENT_TOKENS.
    expected_keys = sorted(npc._window_fixture_texts())
    monkeypatch.setattr(
        npc,
        "offline_probe",
        lambda _img, *_cmd: SimpleNamespace(
            stdout=json.dumps({
                "max_content_tokens": 512,
                "counts": {k: 513 for k in expected_keys},
            })
        ),
    )
    proto_counts = npc.verify_window_fixture_tokens_in_image("img-analyzer")
    assert sorted(proto_counts) == expected_keys
    assert all(v > 512 for v in proto_counts.values())

    # Rejects when a fixture falls at or below MAX_CONTENT_TOKENS.
    monkeypatch.setattr(
        npc,
        "offline_probe",
        lambda _img, *_cmd: SimpleNamespace(
            stdout=json.dumps({
                "max_content_tokens": 512,
                "counts": {k: (512 if k == expected_keys[0] else 513) for k in expected_keys},
            })
        ),
    )
    with pytest.raises(RuntimeError, match="token counts invalid"):
        npc.verify_window_fixture_tokens_in_image("img-analyzer")

    # Verify test_ner_proxy_flow.sh passes --analyzer-image to ner_protocol_checks.py.
    flow_script = (ROOT / "tests/e2e/test_ner_proxy_flow.sh").read_text()
    assert '--analyzer-image "${ANALYZER_IMAGE}"' in flow_script

    # Benchmark profile image probe + markdown summary rendering.
    monkeypatch.setattr(
        bench,
        "offline_probe",
        lambda _img, *_cmd: SimpleNamespace(
            stdout=json.dumps({
                "short": {"min_tokens": 22, "max_tokens": 23},
                "mixed": {"min_tokens": 22, "max_tokens": 927},
                "long": {"min_tokens": 925, "max_tokens": 925},
            })
        ),
    )
    prof_counts = bench.measure_profile_token_counts_in_image(
        "img-analyzer", profile_kinds=("short", "mixed", "long")
    )
    assert prof_counts["mixed"] == {"min_tokens": 22, "max_tokens": 927}

    md = bench.render_markdown_summary({
        "mode": "padding",
        "environment": {
            "machine": "x86_64",
            "processor": "x86_64",
            "cpu_count": 4,
            "triton_instances": 2,
            "analyzer_workers": 1,
            "concurrency_limit": 2,
            "queue_limit": 32,
            "series": 2,
        },
        "profile_names": [],
        "profile_token_counts": prof_counts,
        "aggregated": {"parity_ok": True, "variants": {}},
        "series": [],
    })
    assert "Pinned tokenizer profile token lengths" in md
    assert "`mixed`=22–927" in md
