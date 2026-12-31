"""Deployment context, policy persistence and replica readiness contracts."""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("deployment", ROOT / "scripts/deployment.py")
deployment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deployment)


@pytest.fixture(autouse=True)
def clean_context(monkeypatch):
    for key in ["STACK", "TOPOLOGY", "TOPOLOGY_ENV", "NODE_ROLE", "NODE_CONFIG", "PII_GUARDRAIL_MODE", "PII_MODE_ORIGIN", "ENV_FILE", "LITELLM_PORT", "STACK_START_TIMEOUT", "COMPOSE_COMPATIBILITY", "PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS", *deployment.REMOVED_SETTINGS, *deployment.RESOURCE_KEYS]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ENV_FILE", "/nonexistent/issue96-test-env")


@pytest.mark.parametrize("url,proxy,bypass", [
    ("http://pool.example.org/v1", "http://proxy", ""),
    ("https://pool.example.org/v1?query", "http://proxy", ""),
    ("https://key@pool.example.org/v1", "http://proxy", ""),
    ("https://pool.example.org/../v1", "http://proxy", ""),
    ("https://pool.example.org/v1", "", ""),
    ("https://pool.example.org/v1", "http://proxy", ".example.org"),
    ("https://pool.example.org/v1", "http://proxy", "db,pool.example.org:443"),
    ("https://pool.example.org/v1", "http://proxy", "*"),
    ("https://pool.example.org:8080/v1", "http://proxy", ""),
    ("http://pool.example.org:2455/v1", "http://proxy", ""),
    ("https://pool.example.org:2455/v1", "http://proxy", "pool.example.org:2455"),
    ("https://pool.example.org:2455/v1", "http://proxy", ".example.org"),
    ("https://192.0.2.40/v1", "http://proxy", ""),
    ("https://192.0.2.40:443/v1", "http://proxy", ""),
    ("https://192.0.2.256:2455/v1", "http://proxy", ""),
    ("https://192.0.2.40:2455/v1", "http://proxy", "192.0.2.40:2455"),
    ("https://192.0.2.40:2455/v1", "http://proxy", "192.0.2.0/24"),
])
def test_remote_requires_inspected_origin(url, proxy, bypass):
    with pytest.raises(deployment.DeploymentError):
        deployment.check_remote_url(url, proxy, bypass)


@pytest.mark.parametrize("authority", ["pool.example.org", "pool.example.org:443", "pool.example.org:2455", "192.0.2.40:2455"])
def test_inspected_origins(authority):
    deployment.check_remote_url(f"https://{authority}/v1", "http://proxy", "db,redis")


@pytest.mark.parametrize("stack", ["litellm-presidio", "litellm-presidio-codex-lb"])
@pytest.mark.parametrize("topology", ["functional", "production"])
@pytest.mark.parametrize("enabled", [False, True])
def test_nolim_only_on_litellm_from_env_file(tmp_path, monkeypatch, stack, topology, enabled):
    path = tmp_path / ".env"
    base = "https://provider.example/v1" if enabled else ""
    options = f"OPENAI_NOLIM_ENABLED=true\nOPENAI_NOLIM_BASE_URL={base}\n" if enabled else ""
    path.write_text("CODEX_LB_API_KEY=test\nCODEX_LB_POSTGRES_PASSWORD=test\n" + options)
    monkeypatch.setenv("TOPOLOGY", topology)
    monkeypatch.setenv("OPENAI_NOLIM_ENABLED", str(not enabled).lower())
    monkeypatch.setenv("OPENAI_NOLIM_BASE_URL", "https://wrong.example/v1")
    ctx = deployment.Context(env_file=str(path), stack=stack)
    services = ctx.model["services"]
    env = services["litellm"]["environment"]
    assert env["OPENAI_NOLIM_ENABLED"] == str(enabled).lower()
    assert env["OPENAI_NOLIM_BASE_URL"] == base
    for name, service in services.items():
        if name != "litellm":
            assert not any(k.startswith("OPENAI_NOLIM_") for k in service.get("environment", {}))


@pytest.mark.parametrize("enabled,base,role", [
    ("maybe", "https://provider.example/v1", None),
    ("true", "", None),
    ("true", "http://provider.example/v1", None),
    ("true", "https://provider.example/v1", "compute"),
])
def test_nolim_invalid_before_deployment(tmp_path, monkeypatch, enabled, base, role):
    path = tmp_path / ".env"
    path.write_text(f"OPENAI_NOLIM_ENABLED={enabled}\nOPENAI_NOLIM_BASE_URL={base}\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    if role:
        monkeypatch.setenv("NODE_ROLE", role)
    with pytest.raises(deployment.DeploymentError, match="NOLIM"):
        deployment.Context(env_file=str(path))


@pytest.fixture
def nolim_control(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("operator_nolim", ROOT / "scripts/nolim.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "deployment", deployment)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    ctx = MagicMock(files=["docker-compose.nolim.yml"], counts={"litellm": 2}, start_timeout=30)
    ctx.env_file = tmp_path / ".env"
    ctx.env_file.write_text("OPENAI_NOLIM_ENABLED=true\n")
    monkeypatch.setattr(deployment, "Context", lambda: ctx)
    return module, ctx


def test_nolim_operation_lock_and_protected_checkpoint(nolim_control):
    admin, ctx = nolim_control
    plan = admin.ROOT / "example.plan"
    with admin.installation_lock():
        for action in ("activate", "rollback", "rotate"):
            with pytest.raises(deployment.DeploymentError, match="operation"):
                admin.run(action)
    ctx.compose.assert_not_called()
    admin.save_plan(plan, {"phase": "waiting"})
    assert stat.S_IMODE(plan.stat().st_mode) == 0o600
    assert admin.read_plan(plan) == {"phase": "waiting"}
    plan.chmod(0o644)
    with pytest.raises(deployment.DeploymentError, match="Unsafe"):
        admin.read_plan(plan)


@pytest.fixture
def nolim_pending():
    return {"ready": True, "origin": "test", "claimed": ["model"], "slots": 2, "routes": 0,
            "pending": ["model"], "catalog_models": 1, "legacy_only": [], "unavailable": [],
            "advertised_methods": {"model": []}}


def test_nolim_cutover_checks_both_replicas_and_saves_no_credentials(nolim_control, nolim_pending):
    admin, ctx = nolim_control
    state = nolim_pending
    ctx.compose.side_effect = [json.dumps(s) for s in (state, dict(state, slots=1))]
    with pytest.raises(deployment.DeploymentError, match="differs"):
        admin.run("activate")
    ctx.start.assert_not_called()
    selection = admin.ROOT / "selection.json"
    assert not selection.exists()
    final = dict(state, routes=2, pending=[])
    ctx.compose.side_effect = [json.dumps(s) for s in (state, state, final, final)]
    admin.run("activate")
    ctx.start.assert_called_once_with(force=True, only_litellm=True)
    assert json.loads(selection.read_text()) == {"origin": "test", "claimed": ["model"]}
    assert stat.S_IMODE(selection.stat().st_mode) == 0o644


def test_nolim_activation_waits_for_long_sync_and_resumes(nolim_control, nolim_pending, monkeypatch, capsys):
    admin, ctx = nolim_control
    busy = {"ready": False, "sync_in_progress": True}
    final = dict(nolim_pending, pending=[], routes=2)
    clock = MagicMock()
    clock.monotonic.return_value = 0

    def advance(seconds):
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(admin, "time", clock)
    ctx.start_timeout = 65

    def probe(*args, **kwargs):
        if not ctx.start.called:
            return json.dumps(nolim_pending)
        if clock.monotonic() < 70 and args[3] == "2":
            return json.dumps(busy)
        return json.dumps(final)

    ctx.compose.side_effect = probe
    with pytest.raises(deployment.DeploymentError, match="ingress closed"):
        admin.run("activate")
    assert clock.monotonic() == 65
    assert "sync" in capsys.readouterr().out.lower()
    path = admin.ROOT / "selection.json"
    saved = path.stat().st_ino
    admin.run("activate")
    assert clock.monotonic() >= 70
    assert path.stat().st_ino == saved
    ctx.start.assert_called_once()


def test_nolim_activation_does_not_retry_real_status_failure(nolim_control, nolim_pending):
    admin, ctx = nolim_control
    ctx.compose.side_effect = [json.dumps(nolim_pending)] * 2 + [deployment.DeploymentError("unreachable")]
    with pytest.raises(deployment.DeploymentError, match="unreachable"):
        admin.run("activate")
    assert ctx.compose.call_count == 3
    ctx.start.assert_called_once()


def test_nolim_activation_limits_each_probe_to_remaining_budget(nolim_control, nolim_pending, monkeypatch):
    admin, ctx = nolim_control
    clock = MagicMock()
    clock.monotonic.side_effect = [0, 0, 0, 23]
    monkeypatch.setattr(admin, "time", clock)
    ctx.compose.side_effect = [json.dumps(nolim_pending), admin.subprocess.TimeoutExpired("compose", 7)]
    with pytest.raises(deployment.DeploymentError, match="timed out"):
        admin.run("activate")
    assert [call.kwargs["timeout"] for call in ctx.compose.call_args_list] == [30, 7]
    ctx.start.assert_not_called()
    assert not (admin.ROOT / "selection.json").exists()


def test_nolim_rollback_failure_keeps_drain_and_allows_retry(nolim_control):
    admin, ctx = nolim_control
    ctx.compose.side_effect = [deployment.DeploymentError("busy"), '{"removed": 2}']
    with pytest.raises(deployment.DeploymentError, match="busy"):
        admin.run("rollback")
    assert (admin.ROOT / "drain").is_file()
    with pytest.raises(deployment.DeploymentError, match="rollback"):
        admin.run("activate")
    ctx.start.assert_not_called()
    assert deployment.setting(ctx.env_file, "OPENAI_NOLIM_ENABLED") == "true"
    admin.run("rollback")
    assert not (admin.ROOT / "drain").exists()
    assert deployment.setting(ctx.env_file, "OPENAI_NOLIM_ENABLED") == "false"
    ctx.start.assert_called_once_with(force=True, only_litellm=True)


@pytest.mark.parametrize("nolim", [False, True])
@pytest.mark.parametrize("role", [None, "primary"])
@pytest.mark.parametrize("url", ["https://pool.example.org/v1", "https://pool.example.org:2455/v1", "https://192.0.2.40:2455/v1"])
def test_production_remote_uses_only_the_existing_api_key(tmp_path, monkeypatch, role, url, nolim):
    path = tmp_path / ".env"
    path.write_text(f"CODEX_LB_MODE=remote\nCODEX_LB_BASE_URL={url}\n"
                    "HTTPS_PROXY=http://squid:3128\nCODEX_LB_API_KEY=fake-key\n"
                    "POSTGRES_PASSWORD=test\nUI_PASSWORD=test\nLITELLM_SALT_KEY=test\nLITELLM_MASTER_KEY=test\n")
    if nolim:
        path.write_text(path.read_text() + "OPENAI_NOLIM_ENABLED=true\nOPENAI_NOLIM_BASE_URL=https://provider.example/v1\n")
    monkeypatch.setenv("CODEX_LB_BASE_URL", "http://wrong")
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("TOPOLOGY", "production")
    if role:
        monkeypatch.setenv("NODE_ROLE", role)
        monkeypatch.setenv("NODE_CONFIG", str(ROOT / "deploy/nodes.example.json"))
    ctx = deployment.Context(env_file=str(path), stack="litellm-presidio-codex-lb")
    ctx.guard("preflight")
    services = ctx.model["services"]
    assert set(services) == set(ctx.counts)
    assert not {"codex-lb", "codex-lb-db"} & set(services)
    assert all(port["target"] != 2455 for port in services["nginx"]["ports"])
    llm = services["litellm"]
    assert llm["scale"] == 2
    assert llm["environment"]["CODEX_LB_BASE_URL"] == url
    assert llm["environment"]["CODEX_LB_API_KEY"] == "fake-key"
    assert llm["environment"]["OPENAI_NOLIM_ENABLED"] == str(nolim).lower()
    assert any(m["target"] == "/app/nolim" and m["read_only"] for m in llm["volumes"]) == nolim
    assert llm["environment"]["https_proxy"] == "http://squid:3128"
    assert "codex-lb" not in llm.get("depends_on", {})


@pytest.mark.parametrize("stack,topology,role", [
    ("litellm-presidio", "production", None),
    ("litellm-presidio-codex-lb", "functional", None),
    ("litellm-presidio-codex-lb", "production", "compute"),
])
def test_remote_not_in_other_modes(tmp_path, monkeypatch, stack, topology, role):
    path = tmp_path / ".env"
    path.write_text("CODEX_LB_MODE=remote\n")
    monkeypatch.setenv("TOPOLOGY", topology)
    if role:
        monkeypatch.setenv("NODE_ROLE", role)
    with pytest.raises(deployment.DeploymentError, match="remote требует"):
        deployment.Context(env_file=str(path), stack=stack)


@pytest.mark.parametrize("mode", ["MASK", "mask", "BLOCK", "block"])
def test_mode_is_normalized_and_explicit_choice_persists(tmp_path, monkeypatch, mode):
    path = tmp_path / ".env"
    original = "# Keep secrets intact\nLITELLM_MASTER_KEY=sk-private-value\nOTHER='literal # secret'\n"
    path.write_text(original)
    path.chmod(0o600)
    monkeypatch.setenv("PII_GUARDRAIL_MODE", mode)
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    context = deployment.Context(env_file=str(path))
    context.persist_mode()
    assert path.read_text() == original + f"PII_GUARDRAIL_MODE={mode.lower()}\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.delenv("PII_GUARDRAIL_MODE")
    assert deployment.Context(env_file=str(path)).mode == mode.lower()


def test_mode_update_preserves_existing_permissions(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("SECRET=value\n")
    path.chmod(0o640)
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "BLOCK")
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    deployment.Context(env_file=str(path)).persist_mode()
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_atomic_mode_update_preserves_crlf_and_other_bytes(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    original = b"SECRET='keep # value'\r\nPII_GUARDRAIL_MODE=mask\r\nOTHER=value\r\n"
    path.write_bytes(original)
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "BLOCK")
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    deployment.Context(env_file=str(path)).persist_mode()
    assert path.read_bytes() == original.replace(b"PII_GUARDRAIL_MODE=mask", b"PII_GUARDRAIL_MODE=block")


@pytest.mark.parametrize("value", ["0", "-1", "bad"])
def test_invalid_start_timeout_rejected_before_mutation(monkeypatch, value):
    monkeypatch.setenv("STACK_START_TIMEOUT", value)
    with pytest.raises(deployment.DeploymentError, match="STACK_START_TIMEOUT"):
        deployment.Context()


def test_environment_overrides_file_but_is_not_persisted(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("PII_GUARDRAIL_MODE=block\n")
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "MASK")
    context = deployment.Context(env_file=str(path))
    assert context.mode == "mask"
    context.persist_mode()
    assert path.read_text() == "PII_GUARDRAIL_MODE=block\n"


def test_explicit_value_can_replace_invalid_file_setting(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("export PII_GUARDRAIL_MODE = broken\nOTHER=value\n")
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "BLOCK")
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    deployment.Context(env_file=str(path)).persist_mode()
    assert path.read_text() == "PII_GUARDRAIL_MODE=block\nOTHER=value\n"


def test_explicit_mode_repair_collapses_duplicate_assignments(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("PII_GUARDRAIL_MODE=mask\nOTHER=value\nPII_GUARDRAIL_MODE=broken\n")
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "BLOCK")
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    deployment.Context(env_file=str(path)).persist_mode()
    assert path.read_text() == "PII_GUARDRAIL_MODE=block\nOTHER=value\n"


@pytest.mark.parametrize("value", ["", "OFF", "fail_open", "mas", "mask#typo"])
def test_invalid_mode_rejected_without_touching_file(tmp_path, monkeypatch, value):
    path = tmp_path / ".env"
    path.write_text("PII_GUARDRAIL_MODE=block\nSECRET=keep\n")
    before = path.read_bytes()
    monkeypatch.setenv("PII_GUARDRAIL_MODE", value)
    with pytest.raises(deployment.DeploymentError):
        deployment.Context(env_file=str(path))
    assert path.read_bytes() == before


@pytest.mark.parametrize("line", ["PII_GUARDRAIL_MODE=BLOCK", "PII_GUARDRAIL_MODE='block'", 'PII_GUARDRAIL_MODE="BLOCK" # comment', "export PII_GUARDRAIL_MODE = block # comment"])
def test_scalar_env_formats(tmp_path, line):
    path = tmp_path / ".env"
    path.write_text(line + "\n")
    assert deployment.Context(env_file=str(path)).mode == "block"


def test_functional_default_keeps_existing_compose():
    context = deployment.Context(env_file="/nonexistent/issue96-env")
    assert context.mode == "mask"
    assert context.files == ["docker-compose.yml"]
    assert context.counts["litellm"] == context.counts["presidio-analyzer"] == 1


@pytest.mark.parametrize("extended", [False, True])
def test_production_files_and_counts(monkeypatch, extended):
    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context(stack="litellm-presidio-codex-lb" if extended else "litellm-presidio")
    assert context.counts["litellm"] == 2
    assert context.counts["presidio-analyzer"] == 24
    assert len(context.counts) == (8 if extended else 6)
    assert "docker-compose.production.yml" in context.files
    assert ("docker-compose.production.codex-lb.yml" in context.files) == extended
    assert context.environment["PII_GUARDRAIL_MODE"] == context.mode


@pytest.mark.parametrize("key,value", [("ANALYZER_REPLICAS", "0"), ("LITELLM_REPLICAS", "1.5"), ("DB_CPUS", "nan"), ("REDIS_CPUS", "0"), ("ANALYZER_MEMORY", "0g"), ("LITELLM_MEMORY", "-1g"), ("PII_GUARDRAIL_MODE", "mask"), ("CODEX_LB_API_KEY", "secret")])
def test_topology_file_rejects_invalid_resources_and_secret_keys(tmp_path, monkeypatch, key, value):
    path = tmp_path / "production.env"
    path.write_text(f"{key}={value}\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    with pytest.raises(deployment.DeploymentError):
        deployment.Context()


def test_custom_file_overrides_only_given_resources(tmp_path, monkeypatch):
    path = tmp_path / "resources with spaces.env"
    path.write_text("ANALYZER_REPLICAS=2\nANALYZER_MEMORY=3g\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    context = deployment.Context()
    assert context.counts["presidio-analyzer"] == 2
    assert context.values["ANALYZER_MEMORY"] == "3g"
    assert context.values["LITELLM_MEMORY"] == "4g"


def test_triton_is_part_of_the_functional_stack():
    context = deployment.Context()
    assert context.files == ["docker-compose.yml"]
    assert context.counts["ner-triton"] == 1
    assert context.counts["presidio-analyzer"] == 1


def test_production_uses_measured_resource_file_and_allows_smaller_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context()
    assert context.files == [
        "docker-compose.yml",
        "docker-compose.production.yml",
    ]
    assert context.counts["presidio-analyzer"] == 24
    assert context.counts["ner-triton"] == 12
    assert context.values["TRITON_CPUS"] == "2.0"
    assert context.values["TRITON_MODEL_INSTANCES"] == "2"
    path = tmp_path / "override.env"
    path.write_text("ANALYZER_REPLICAS=3\nTRITON_MODEL_INSTANCES=6\nTRITON_REPLICAS=2\n")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    context = deployment.Context()
    assert context.counts["presidio-analyzer"] == 3
    assert context.counts["ner-triton"] == 2
    assert context.values["TRITON_MODEL_INSTANCES"] == "6"


@pytest.mark.parametrize("extended,cpu,gib", [(False, 56, 124.25), (True, 59, 130.25)])
def test_standard_production_uses_measured_overcommit_not_reservation(monkeypatch, extended, cpu, gib):
    from decimal import Decimal

    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context(stack="litellm-presidio-codex-lb" if extended else "litellm-presidio")
    assert context.values["ANALYZER_CPUS"] == "1.0"
    assert context.values["ANALYZER_MEMORY"] == "2g"
    assert context.values["TRITON_MEMORY"] == "4g"
    assert context.values["REDIS_MEMORY"] == "16g"
    names = {"presidio-analyzer": "ANALYZER", "ner-triton": "TRITON"}
    total_cpu = Decimal(0)
    total_memory = 0
    for service, count in context.counts.items():
        prefix = names.get(service, service.upper().replace("-", "_"))
        total_cpu += Decimal(context.values[prefix + "_CPUS"]) * count
        total_memory += deployment.memory_bytes(context.values[prefix + "_MEMORY"]) * count
    assert total_cpu == cpu
    assert total_memory == int(gib * 1024**3)
    assert total_cpu > 32
    assert total_memory > 64_000_000_000


@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("topology", ["functional", "production"])
@pytest.mark.parametrize("override", ["default", "file", "environment"])
def test_effective_profile_keeps_functional_and_explicit_queue_settings(tmp_path, monkeypatch, extended, topology, override):
    path = tmp_path / ".env"
    body = (ROOT / ".env.example").read_text()
    body += "\nCODEX_LB_POSTGRES_PASSWORD=topology-test-only\nCODEX_LB_API_KEY=topology-test-only\n"
    if override in {"file", "environment"}:
        body += "PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS=17\n"
    if override == "environment":
        monkeypatch.setenv("PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS", "23")
    path.write_text(body)
    monkeypatch.setenv("TOPOLOGY", topology)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "profile-contract-only")
    context = deployment.Context(env_file=str(path),
        stack="litellm-presidio-codex-lb" if extended else "litellm-presidio")
    services = context.model["services"]
    analyzer = services["presidio-analyzer"]
    if extended:
        assert services["litellm"]["environment"]["CODEX_LB_BASE_URL"] == "http://codex-lb:2455/v1"
    env = analyzer["environment"]
    expected = "23" if override == "environment" else "17" if override == "file" else "45" if topology == "production" else "30"
    assert env["PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS"] == expected
    assert env["PRESIDIO_ANALYZER_WORKERS"] == "1"
    assert env["PRESIDIO_ANALYZER_CONCURRENCY_LIMIT"] == "2"
    assert env["PRESIDIO_ANALYZER_QUEUE_LIMIT"] == "32"
    assert env["PRESIDIO_ANALYZER_NER_BATCH_SIZE"] == "4"
    assert services["ner-triton"]["environment"]["TRITON_MODEL_INSTANCES"] == "2"
    assert services["litellm"]["environment"]["PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS"] == "20"
    assert services["litellm"]["environment"]["PII_GUARDRAIL_ANALYZER_MAX_KEEPALIVE_CONNECTIONS"] == "10"
    assert services["litellm"]["environment"]["PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS"] == "240.0"
    readiness = "/etc/nginx/conf.d/litellm-readiness.conf"
    mounts = [v for v in services["nginx"]["volumes"] if v["target"] == readiness]
    assert len(mounts) == (1 if topology == "production" else 0)
    assert all(v["read_only"] for v in mounts)
    assert all(port["target"] != 4001 for port in services["nginx"]["ports"])
    if topology == "production":
        assert services["litellm"]["scale"] == 2
        assert analyzer["scale"] == 24 and int(analyzer["mem_limit"]) == 2*1024**3
        assert services["ner-triton"]["scale"] == 12
        assert int(services["ner-triton"]["mem_limit"]) == 4*1024**3
    else:
        assert context.counts["litellm"] == context.counts["presidio-analyzer"] == context.counts["ner-triton"] == 1
        assert all("mem_limit" not in services[name] and "cpus" not in services[name]
                   for name in ("litellm", "presidio-analyzer", "ner-triton"))


def test_matching_triton_settings_do_not_require_a_new_override_file(monkeypatch):
    monkeypatch.setenv("TRITON_REPLICAS", "1")
    monkeypatch.setenv("TRITON_MODEL_INSTANCES", "2")
    assert deployment.Context().counts["ner-triton"] == 1
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TRITON_REPLICAS", "12")
    assert deployment.Context().counts["ner-triton"] == 12


@pytest.mark.parametrize("value", ["0", "2.5", "x", "33"])
def test_triton_instances_must_be_a_positive_count(tmp_path, monkeypatch, value):
    path = tmp_path / "production.env"
    path.write_text(f"TRITON_MODEL_INSTANCES={value}\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    with pytest.raises(deployment.DeploymentError):
        deployment.Context()


def test_unified_compose_carries_only_operational_ner_settings():
    import yaml

    triton = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    ner = yaml.safe_load((ROOT / "docker-compose.ner.yml").read_text())["services"]
    analyzer = dict(item.split("=", 1) for item in ner["presidio-analyzer"]["environment"])
    assert not deployment.REMOVED_SETTINGS.intersection(analyzer)
    assert analyzer["PRESIDIO_ANALYZER_WORKERS"] == "${PRESIDIO_ANALYZER_WORKERS:-1}"
    assert ner["ner-triton"]["environment"]["TRITON_MODEL_INSTANCES"] == "2"
    assert analyzer["PRESIDIO_ANALYZER_CONCURRENCY_LIMIT"] == "${PRESIDIO_ANALYZER_CONCURRENCY_LIMIT:-2}"
    assert analyzer["PRESIDIO_ANALYZER_QUEUE_LIMIT"] == "${PRESIDIO_ANALYZER_QUEUE_LIMIT:-32}"
    assert analyzer["PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS"] == "${PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS:-30}"
    for service in ("litellm", "presidio-analyzer", "ner-triton", "redis", "db", "nginx"):
        assert "mem_limit" not in triton["services"][service]
        assert "cpus" not in triton["services"][service]
    assert "ports" not in triton["services"]["ner-triton"]
    class ComposeLoader(yaml.SafeLoader):
        pass
    ComposeLoader.add_constructor("!reset", lambda loader, node: None)
    production = yaml.load((ROOT / "docker-compose.production.yml").read_text(), Loader=ComposeLoader)["services"]["ner-triton"]
    assert production["cpus"] == "${TRITON_CPUS:-2.0}"
    assert production["mem_limit"] == "${TRITON_MEMORY:-4g}"
    assert production["labels"]["ru-llm-proxy.topology"] == "production"


@pytest.mark.parametrize("target", ["setup", "up", "restart", "down", "logs", "health", "metrics", "guardrails-smoke", "client-auth-smoke", "update-litellm"])
def test_make_invalid_mode_fails_before_any_mutation(tmp_path, target):
    path = tmp_path / ".env"
    path.write_text("SECRET=unchanged\nPII_GUARDRAIL_MODE=block\n")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(["make", target, "STACK=litellm-presidio", f"ENV_FILE={path}", "PII_GUARDRAIL_MODE=TYPO"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "MASK или BLOCK" in result.stderr
    assert path.read_text() == "SECRET=unchanged\nPII_GUARDRAIL_MODE=block\n"


def test_common_build_validation_does_not_require_stack_or_call_docker(tmp_path):
    environment = dict(os.environ)
    for key in ("STACK", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES"):
        environment.pop(key, None)
    result = subprocess.run(["make", "require-deployment", f"ENV_FILE={tmp_path / '.env'}",
                             f"PYTHON_LOCAL={sys.executable}"], cwd=ROOT, env=environment,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def container(service, name, mode="mask", healthy=True):
    return {"Id": name, "Image": "current-image", "Name": "/" + name, "State": {"Running": True, "Health": {"Status": "healthy" if healthy else "unhealthy"}}, "Config": {"Labels": {"com.docker.compose.service": service}, "Env": [f"PII_GUARDRAIL_MODE={mode}"]}}


def test_health_checks_each_replica_not_only_load_balancer(monkeypatch):
    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context()
    items = [container(service, f"{service}-{index}") for service, count in context.counts.items() for index in range(count)]
    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "ner_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_route_ready", lambda _: True)
    monkeypatch.setattr(context, "gateway_ready", lambda _: True)
    context.health()
    items[-1]["State"]["Health"]["Status"] = "unhealthy"
    with pytest.raises(deployment.DeploymentError, match="не готов"):
        context.health()


def test_health_rejects_broken_frontend_even_when_instances_are_ready(monkeypatch):
    context = deployment.Context()
    items = [container(service, service) for service in context.counts]
    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "ner_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_route_ready", lambda _: True)
    monkeypatch.setattr(context, "gateway_ready", lambda _: False)
    with pytest.raises(deployment.DeploymentError, match="маршрут"):
        context.health()


@pytest.mark.parametrize("extended", [False, True])
def test_gateway_readiness_checks_real_routes(monkeypatch, extended):
    context = deployment.Context(stack="litellm-presidio-codex-lb" if extended else "litellm-presidio")
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(deployment.subprocess, "run", run)
    assert context.gateway_ready([container("nginx", "ingress")])
    assert [call[-1] for call in calls] == ["http://127.0.0.1/health/liveliness"] + (["http://127.0.0.1:2455/health/ready"] if extended else [])
    monkeypatch.setattr(deployment.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1))
    assert not context.gateway_ready([container("nginx", "ingress")])


def test_health_rejects_missing_replica_and_wrong_mode(monkeypatch):
    context = deployment.Context()
    items = [container(service, service) for service in context.counts]
    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "ner_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_route_ready", lambda _: True)
    items[3]["Config"]["Env"] = ["PII_GUARDRAIL_MODE=block"]
    with pytest.raises(deployment.DeploymentError, match="работает BLOCK"):
        context.health()
    items.pop()
    with pytest.raises(deployment.DeploymentError, match="найдено 0"):
        context.health()


def test_cold_start_is_incremental_but_up_does_not_shrink_live_pool(monkeypatch):
    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context()
    assert list(context.start_counts([], "presidio-analyzer")) == list(range(1, 25))
    previous = [container("presidio-analyzer", str(index)) for index in range(24)]
    assert list(context.start_counts(previous, "presidio-analyzer")) == [24]


@pytest.fixture
def scale_pool(monkeypatch):
    pool = deployment.litellm_pool
    clock = SimpleNamespace(now=0, requests=[])
    monkeypatch.setattr(pool, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda delay: setattr(clock, "now", clock.now + delay)))
    rows = [container("nginx", "gateway"), container("litellm", "one"), container("litellm", "two")]
    for i, row in enumerate(rows):
        row["NetworkSettings"] = {"Networks": {name: {"IPAddress": f"10.{net}.0.{i + 1}"}
                                               for net, name in enumerate(("stack", "extended"))}}
    rows[1]["NetworkSettings"]["Networks"]["unshared"] = {"IPAddress": "10.2.0.2"}
    dns = {"10.1.0.2", "10.1.0.3"}
    monkeypatch.setattr(pool, "_dns", lambda *_: dns)

    def probe(*_):
        clock.requests.append(clock.now)
        return sorted(dns)[len(clock.requests) % 2]

    monkeypatch.setattr(pool, "_probe", probe)
    return pool, rows, dns, clock


@pytest.mark.parametrize("fault,reason", [
    ("missing", "replicas"), ("partial", "dns"), ("stale", "dns"), ("mixed", "dns"),
    ("unshared", "dns"), ("uneven", "coverage"), ("unreachable", "route"), ("removed", "route"),
])
def test_scale_down_refuses_incomplete_or_stale_pool(monkeypatch, scale_pool, fault, reason):
    pool, rows, dns, clock = scale_pool
    if fault == "missing":
        rows[1]["State"]["Running"] = False
    elif fault in ("partial", "stale", "mixed", "unshared"):
        answers = {"partial": {"10.1.0.2"}, "stale": dns | {"10.1.0.4"},
                   "mixed": {"10.0.0.2", "10.1.0.3"}, "unshared": {"10.2.0.2", "10.2.0.3"}}
        monkeypatch.setattr(pool, "_dns", lambda *_: answers[fault])
    else:
        # A single successful GET, even if the next attempt fails, used to be enough.
        second = {"uneven": "10.1.0.2", "unreachable": None, "removed": "10.1.0.4"}[fault]
        attempts = iter(["10.1.0.2", second] * 40)
        monkeypatch.setattr(pool, "_probe", lambda *_: next(attempts))
    with pytest.raises(TimeoutError, match=reason):
        pool.wait_for_pool(lambda deadline: rows, 3, 2, 15)
    assert clock.now == 15


@pytest.mark.parametrize("fault", ["excluded", "dns-change", "replacement"])
def test_scale_down_restarts_full_observation_window(monkeypatch, scale_pool, fault):
    pool, rows, dns, clock = scale_pool
    original = pool._probe

    def probe(*args):
        peer = original(*args)
        if clock.now == 10:
            if fault == "excluded":
                return "10.1.0.4"  # an old peer re-enters after passive exclusion
            if fault == "replacement":
                rows[1]["Id"] = "new"  # same IP, new instance
        return peer

    def resolve(*_):
        if clock.now < 2 or (fault == "dns-change" and clock.now == 10 and 10 in clock.requests):
            return dns | {"10.1.0.4"}
        return dns

    monkeypatch.setattr(pool, "_dns", resolve)
    monkeypatch.setattr(pool, "_probe", probe)
    remaining = pool.wait_for_pool(lambda deadline: rows, 5, 2, 30)
    assert clock.now == 22 and remaining == 8
    assert min(clock.requests) == 2
    assert clock.requests.count(11) == clock.requests.count(22) == 6


@pytest.mark.parametrize("result,expected", [
    ("HTTP/1.1 200 OK\n  X-LiteLLM-Peer: 10.1.0.2:4000\n", "10.1.0.2"),
    ("HTTP/1.1 502 Error\n  X-LiteLLM-Peer: 10.1.0.2:4000\n", None),
    ("HTTP/1.1 200 OK\n  X-LiteLLM-Peer: 10.1.0.4:4000, 10.1.0.2:4000\n", None),
    ("HTTP/1.1 302 Found\n  HTTP/1.1 200 OK\n  X-LiteLLM-Peer: 10.1.0.2:4000\n", None),
    ("HTTP/1.1 200 OK\n", None),
])
def test_scale_down_requires_one_successful_attempt(monkeypatch, result, expected):
    pool = deployment.litellm_pool
    monkeypatch.setattr(pool, "_exec", lambda *_: SimpleNamespace(stderr=result))
    assert pool._probe("gateway", 60) == expected


@pytest.mark.parametrize("topology,role,only,previous,expected", [
    ("production", None, False, 3, True), ("production", "primary", True, 3, True),
    ("production", "primary", False, 3, True), ("functional", None, False, 2, False),
    ("production", None, False, 2, False), ("production", None, True, 1, False),
    ("production", "compute", False, 0, False), ("production", None, False, 0, False),
])
def test_wait_for_actual_production_scale_down(monkeypatch, topology, role, only, previous, expected):
    monkeypatch.setenv("TOPOLOGY", topology)
    if role:
        monkeypatch.setenv("NODE_ROLE", role)
    ctx = deployment.Context()
    ctx._model = {"name": "test", "services": {"litellm": {}}}
    items = [container("litellm", str(i)) for i in range(previous + 1)]
    items[-1]["State"]["Running"] = False
    for item in items:
        item["Config"]["Labels"]["ru-llm-proxy.topology"] = topology
    calls = []
    monkeypatch.setattr(ctx, "containers", lambda: items if role != "compute" else [])
    for method in ("prepare_runtime", "summary", "guard", "persist_mode"):
        monkeypatch.setattr(ctx, method, lambda *_: None)
    monkeypatch.setattr(ctx, "compose", lambda *args, **kw: "service changed")
    monkeypatch.setattr(ctx, "health", lambda wait=0, services=None: calls.append((wait, services)))

    def wait(containers, before, after, timeout):
        assert (containers, before, after, timeout) == (ctx.containers, 3, 2, ctx.start_timeout)
        assert calls[-1] == (timeout, {"litellm": 2})
        calls.append("pool")
        return 20

    monkeypatch.setattr(deployment.litellm_pool, "wait_for_pool", wait)
    ctx.start(only_litellm=only)
    assert ("pool" in calls) == expected
    assert calls[-1] == (20 if expected else ctx.start_timeout, None)


def test_scale_down_inspect_timeout_has_a_bounded_safe_reason(scale_pool):
    pool, _, _, clock = scale_pool

    def stalled(deadline):
        assert deadline == 4
        clock.now = deadline
        raise subprocess.TimeoutExpired("private-sentinel", 4)

    with pytest.raises(TimeoutError, match="^inspect$"):
        pool.wait_for_pool(stalled, 3, 2, 4)
    assert clock.now == 4 and not clock.requests


def test_production_proxy_does_not_retry_sent_model_posts():
    config = (ROOT / "nginx/conf.d/production.conf").read_text()
    model_route = config.split("listen 80;", 1)[1].split("listen 5001;", 1)[0]
    assert "non_idempotent" not in model_route
    assert "proxy_buffering off;" in model_route
    assert "server litellm:4000 resolve;" in config
    assert "server presidio-analyzer:5001 resolve;" in config


@pytest.mark.parametrize("name,routes", [("default.conf", 1), ("production.conf", 2)])
def test_nginx_waits_for_large_preprocessing_without_changing_codex_route(name, routes):
    config = (ROOT / "nginx/conf.d" / name).read_text()
    preprocessing_routes, codex_route = config.split("listen 2455;", 1)
    assert preprocessing_routes.count("proxy_read_timeout 1500s;") == routes
    assert preprocessing_routes.count("proxy_send_timeout 1500s;") == routes
    assert "proxy_read_timeout 600s;" in codex_route
    assert "proxy_send_timeout 600s;" in codex_route
    assert "proxy_buffering off;" in preprocessing_routes


def test_production_metrics_are_scraped_per_container():
    source = (ROOT / "scripts/deployment.py").read_text()
    assert '["docker", "exec", item["Id"], "python3", "-c", code]' in source
    assert "context.metrics()" in source


@pytest.mark.parametrize("only_litellm", [False, True])
def test_force_restart_starts_full_nginx_then_models_sequentially(monkeypatch, only_litellm):
    monkeypatch.setenv("TOPOLOGY", "production")
    context = deployment.Context()
    context._model = {"name": "test"}
    calls = []
    previous = [container(service, f"{service}-{i}") for service, count in context.counts.items() for i in range(count)]
    monkeypatch.setattr(context, "containers", lambda: previous)
    monkeypatch.setattr(context, "summary", lambda: None)
    monkeypatch.setattr(context, "guard", lambda operation: calls.append(("guard", operation)))
    monkeypatch.setattr(context, "persist_mode", lambda: calls.append(("persist",)))
    monkeypatch.setattr(context, "compose", lambda *args: calls.append(args))
    monkeypatch.setattr(context, "health", lambda *args, **kwargs: None)
    context.start(force=True, only_litellm=only_litellm)
    assert ("stop", "nginx") not in calls
    assert calls.index(("stop", "litellm")) < calls.index(("persist",))
    up = [args for args in calls if args[0] == "up"]
    analyzer = [args for args in up if args[-1] == "presidio-analyzer"]
    assert len(analyzer) == (0 if only_litellm else 24)
    if analyzer:
        assert [args[args.index("--scale") + 1] for args in analyzer] == [f"presidio-analyzer={i}" for i in range(1, 25)]
    lite = [args for args in up if args[-1] == "litellm"]
    assert [args[args.index("--scale") + 1] for args in lite] == ["litellm=1", "litellm=2"]
    assert "--force-recreate" in lite[0] and "--force-recreate" not in lite[1]
    assert up[0][-1] == "nginx"
    assert "--force-recreate" in up[0]
    assert ("exec", "-T", "nginx", "nginx", "-t") in calls
    triton = [args for args in up if args[-1] == "ner-triton"]
    assert len(triton) == (0 if only_litellm else 12)
    if triton:
        assert [args[args.index("--scale") + 1] for args in triton] == [f"ner-triton={i}" for i in range(1, 13)]
        assert "--force-recreate" in triton[0] and "--force-recreate" not in triton[1]
    if triton:
        assert up.index(triton[0]) < up.index(analyzer[0]) < up.index(lite[0])
    if only_litellm:
        assert all(args[-1] in {"nginx", "litellm"} for args in up)


@pytest.mark.parametrize("topology,mode,stop_lite", [("functional", "mask", False), ("functional", "block", True), ("production", "mask", True)])
def test_up_closes_direct_functional_ingress_before_policy_or_topology_switch(monkeypatch, topology, mode, stop_lite):
    monkeypatch.setenv("TOPOLOGY", topology)
    monkeypatch.setenv("PII_GUARDRAIL_MODE", mode)
    context = deployment.Context()
    context._model = {"name": "test", "services": {service: {"image": service} for service in context.counts}}
    items = [container(service, service) for service in context.counts]
    for item in items:
        item["Config"]["Labels"]["com.docker.compose.config-hash"] = "unchanged"
    calls = []

    def compose(*args, **kwargs):
        calls.append(args)
        return "service unchanged" if args[0] == "config" else None

    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "summary", lambda: None)
    monkeypatch.setattr(context, "guard", lambda _: None)
    monkeypatch.setattr(context, "compose", compose)
    monkeypatch.setattr(deployment.subprocess, "check_output", lambda *args, **kwargs: "current-image")
    monkeypatch.setattr(context, "health", lambda *args, **kwargs: None)
    monkeypatch.setattr(context, "persist_mode", lambda: calls.append(("persist",)))
    context.start()
    assert ("stop", "nginx") not in calls
    assert (("stop", "litellm") in calls) == stop_lite
    if stop_lite:
        assert calls.index(("stop", "litellm")) < calls.index(("persist",))


@pytest.mark.parametrize("updated_service", ["presidio-analyzer", "litellm", "ner-triton"])
@pytest.mark.parametrize("explicit_image", [False, True])
@pytest.mark.parametrize("compatibility", ["off", "environment", "file"])
def test_same_tag_image_update_starts_changed_pool_sequentially(tmp_path, monkeypatch, updated_service, explicit_image, compatibility):
    monkeypatch.setenv("TOPOLOGY", "production")
    if compatibility == "environment":
        monkeypatch.setenv("COMPOSE_COMPATIBILITY", "true")
    elif compatibility == "file":
        path = tmp_path / ".env"
        path.write_text("COMPOSE_COMPATIBILITY=true\n")
        monkeypatch.setenv("ENV_FILE", str(path))
    context = deployment.Context()
    context._model = {"name": "test", "services": {service: {"image": service} if explicit_image else {} for service in context.counts}}
    items = [container(service, f"{service}-{i}") for service, count in context.counts.items() for i in range(count)]
    for item in items:
        item["Config"]["Labels"]["com.docker.compose.config-hash"] = "unchanged"
        item["Config"]["Labels"]["ru-llm-proxy.topology"] = "production"
    calls = []

    def compose(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("config", "--hash"):
            return "service unchanged"
        if args[:2] == ("config", "--images"):
            return "dependency-image\nrequested-image"

    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "summary", lambda: None)
    monkeypatch.setattr(context, "guard", lambda _: None)
    monkeypatch.setattr(context, "compose", compose)
    monkeypatch.setattr(context, "health", lambda *args, **kwargs: None)
    images = []
    separator = "_" if compatibility != "off" else "-"

    def inspect_image(command, **kwargs):
        images.append(command[-1])
        return "new-image" if command[-1] == (updated_service if explicit_image else f"test{separator}{updated_service}") else "current-image"

    monkeypatch.setattr(deployment.subprocess, "check_output", inspect_image)
    context.start()
    up = [args for args in calls if args[0] == "up"]
    analyzer = [args for args in up if args[-1] == "presidio-analyzer"]
    assert [args[args.index("--scale") + 1] for args in analyzer] == ([f"presidio-analyzer={i}" for i in range(1, 25)] if updated_service == "presidio-analyzer" else ["presidio-analyzer=24"])
    lite = [args for args in up if args[-1] == "litellm"]
    assert [args[args.index("--scale") + 1] for args in lite] == (["litellm=1", "litellm=2"] if updated_service == "litellm" else ["litellm=2"])
    assert images == (["litellm", "presidio-analyzer", "ner-triton"] if explicit_image else [f"test{separator}{s}" for s in ("litellm", "presidio-analyzer", "ner-triton")])


def test_failed_model_readiness_does_not_start_litellm_but_keeps_full_nginx(monkeypatch):
    context = deployment.Context()
    context._model = {"name": "test"}
    calls = []
    monkeypatch.setattr(context, "containers", lambda: [container("nginx", "nginx")])
    monkeypatch.setattr(context, "summary", lambda: None)
    monkeypatch.setattr(context, "guard", lambda _: None)
    monkeypatch.setattr(context, "compose", lambda *args: calls.append(args))

    def readiness(wait=0, services=None):
        if "presidio-analyzer" in services:
            raise deployment.DeploymentError("NER не готова")

    monkeypatch.setattr(context, "health", readiness)
    with pytest.raises(deployment.DeploymentError, match="NER"):
        context.start()
    assert ("stop", "nginx") not in calls
    assert any(args[0] == "up" and args[-1] == "nginx" for args in calls)
    assert not any(args[0] == "up" and args[-1] == "litellm" for args in calls)


def test_setup_rejects_live_policy_change_before_writing_env(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("PII_GUARDRAIL_MODE=mask\nSECRET=keep\n")
    monkeypatch.setenv("PII_GUARDRAIL_MODE", "BLOCK")
    monkeypatch.setenv("PII_MODE_ORIGIN", "command line")
    context = deployment.Context(env_file=str(path))
    monkeypatch.setattr(context, "containers", lambda: [container("litellm", "proxy")])
    monkeypatch.setattr(context, "guard", lambda _: None)
    with pytest.raises(deployment.DeploymentError, match="make down"):
        context.setup()
    assert path.read_text() == "PII_GUARDRAIL_MODE=mask\nSECRET=keep\n"


def test_mutation_requires_actual_topology_and_complete_stack(monkeypatch):
    context = deployment.Context()
    item = container("litellm", "proxy")
    item["Config"]["Labels"]["ru-llm-proxy.topology"] = "production"
    monkeypatch.setattr(context, "containers", lambda: [item])
    with pytest.raises(deployment.DeploymentError, match="TOPOLOGY=production"):
        context.guard("mutation")
    context.guard("switch")
    monkeypatch.setattr(context, "containers", lambda: [container("codex-lb", "codex")])
    with pytest.raises(deployment.DeploymentError, match="расширенный состав"):
        context.guard("switch")


def test_duplicate_mode_and_resource_settings_are_rejected(tmp_path, monkeypatch):
    path = tmp_path / "settings.env"
    path.write_text("PII_GUARDRAIL_MODE=mask\nPII_GUARDRAIL_MODE=block\n")
    with pytest.raises(deployment.DeploymentError, match="Повторная"):
        deployment.Context(env_file=str(path))
    path.write_text("ANALYZER_REPLICAS=2\nANALYZER_REPLICAS=4\n")
    with pytest.raises(deployment.DeploymentError, match="Повторная"):
        deployment.resources(path)


@pytest.mark.parametrize("key", sorted(deployment.REMOVED_SETTINGS))
@pytest.mark.parametrize("source", ["environment", "file"])
def test_removed_settings_fail_before_docker_or_file_mutation(tmp_path, monkeypatch, key, source):
    path = tmp_path / ".env"
    path.write_text(f"{key}=synthetic-private-value\n" if source == "file" else "SECRET=preserved\n")
    before = path.read_bytes()
    if source == "environment":
        monkeypatch.setenv(key, "synthetic-private-value")
    monkeypatch.setattr(deployment.subprocess, "run", lambda *_a, **_k: pytest.fail("Docker was called"))
    with pytest.raises(deployment.DeploymentError, match=key) as error:
        deployment.Context(env_file=str(path))
    assert "synthetic-private-value" not in str(error.value)
    assert path.read_bytes() == before


@pytest.mark.parametrize("value", ["0", "", "1.5", "-1", "bad"])
def test_triton_replica_count_must_be_a_positive_integer(tmp_path, monkeypatch, value):
    path = tmp_path / "resources.env"
    path.write_text("TRITON_REPLICAS=" + value + "\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    with pytest.raises(deployment.DeploymentError, match="TRITON_REPLICAS"):
        deployment.Context()


@pytest.mark.parametrize("count", [3, 4, 8])
def test_larger_triton_pool_uses_existing_resource_file_and_sequential_start(tmp_path, monkeypatch, count):
    path = tmp_path / "resources.env"
    path.write_text(f"TRITON_REPLICAS={count}\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    context = deployment.Context()
    assert context.counts["ner-triton"] == count
    assert list(context.start_counts([], "ner-triton")) == list(range(1, count + 1))
    assert context.values["TRITON_MODEL_INSTANCES"] == "2"


def test_larger_pool_requires_every_triton_identity_not_just_gateway(tmp_path, monkeypatch):
    path = tmp_path / "resources.env"
    path.write_text("TRITON_REPLICAS=4\n")
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv("TOPOLOGY_ENV", str(path))
    context = deployment.Context()
    items = [container(service, f"{service}-{index}") for service, count in context.counts.items() for index in range(count)]
    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "ner_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_route_ready", lambda _: True)
    monkeypatch.setattr(context, "gateway_ready", lambda _: True)
    checked = []
    monkeypatch.setattr(context, "triton_readiness", lambda item: checked.append(item["Id"]) or "ready")
    context.health()
    assert checked == [f"ner-triton-{index}" for index in range(4)]
    monkeypatch.setattr(context, "triton_readiness", lambda item: "identity_mismatch" if item["Id"] == "ner-triton-3" else "ready")
    with pytest.raises(deployment.DeploymentError, match="ner-triton-3: не готов.*комплект Triton не подтверждён"):
        context.health()


@pytest.mark.parametrize("key,value", [
    ("TRITON_REPLICAS", "1"), ("TRITON_MODEL_INSTANCES", "1"),
    ("TRITON_CPUS", "4"), ("TRITON_MEMORY", "8g"),
])
def test_triton_resource_conflicts_are_not_silently_overwritten(monkeypatch, key, value):
    monkeypatch.setenv("TOPOLOGY", "production")
    monkeypatch.setenv(key, value)
    with pytest.raises(deployment.DeploymentError, match="противоречит"):
        deployment.Context()


@pytest.mark.parametrize("key,value", [
    ("PRESIDIO_ANALYZER_WORKERS", "0"), ("PRESIDIO_ANALYZER_CONCURRENCY_LIMIT", "-1"),
    ("PRESIDIO_ANALYZER_QUEUE_LIMIT", "-1"), ("PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS", "nan"),
    ("PRESIDIO_ANALYZER_TRITON_TIMEOUT_SECONDS", "0"),
    ("PRESIDIO_ANALYZER_NER_BATCH_SIZE", "33"),
])
def test_invalid_operational_ner_settings_fail_early(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(deployment.DeploymentError, match=key):
        deployment.Context()


def test_each_triton_must_match_independent_target_image_metadata(monkeypatch):
    context = deployment.Context()
    expected = {"model_id": "fixed/model", "revision": "fixed-revision", "onnx_sha256": "a" * 64}
    context._model = {"services": {"ner-triton": {"image": "trusted-target-image"}}}
    commands = []
    def image(command, **kwargs):
        commands.append(command)
        return json.dumps(expected)
    monkeypatch.setattr(deployment.subprocess, "check_output", image)
    responses = iter([expected, {**expected, "onnx_sha256": "b" * 64}])
    monkeypatch.setattr(deployment.subprocess, "run", lambda command, **kw:
                        subprocess.CompletedProcess(command, 0, json.dumps(next(responses))))
    assert context.triton_readiness(container("ner-triton", "first")) == "ready"
    assert context.triton_readiness(container("ner-triton", "second")) == "identity_mismatch"
    assert len(commands) == 1
    assert commands[0][1:6] == ["run", "--rm", "--network", "none", "--entrypoint"]
    assert "trusted-target-image" in commands[0]


def test_ready_replicas_do_not_hide_an_unready_internal_nginx_route(monkeypatch):
    context = deployment.Context()
    items = [container(service, service) for service in context.counts]
    monkeypatch.setattr(context, "containers", lambda: items)
    monkeypatch.setattr(context, "ner_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "triton_readiness", lambda _: "ready")
    monkeypatch.setattr(context, "gateway_ready", lambda _: True)
    monkeypatch.setattr(context, "triton_route_ready", lambda _: False)
    with pytest.raises(deployment.DeploymentError, match="внутренний маршрут"):
        context.health(services={"ner-triton": 1})


def test_internal_route_probe_is_only_a_control_get(monkeypatch):
    context = deployment.Context()
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(deployment.subprocess, "run", run)
    assert context.triton_route_ready([container("nginx", "gateway")])
    assert calls[0][-1] == "http://127.0.0.1:8000/v2/models/tiny2/versions/1/ready"
    assert "wget" in calls[0] and "POST" not in calls[0]


def test_internal_triton_route_does_not_replay_post_and_is_not_published():
    config = (ROOT / "nginx/conf.d/triton.conf").read_text()
    assert "server ner-triton:8000 resolve" in config
    assert "least_conn;" in config and "proxy_next_upstream off;" in config
    assert "listen 8000;" in config
    assert "non_idempotent" not in config


def test_analyzer_503_is_not_replayed_or_counted_as_a_failed_peer():
    config = (ROOT / "nginx/conf.d/production.conf").read_text()
    analyzer = config.split("listen 5001;", 1)[1].split("server {", 1)[0]
    assert "proxy_next_upstream error http_502 non_idempotent;" in analyzer
    assert "http_503" not in analyzer
    assert "proxy_next_upstream_tries 2;" in analyzer
    assert "proxy_next_upstream error timeout;" in config.split("listen 5001;", 1)[0]
    assert "max_fails=0" not in config


@pytest.mark.parametrize("encoded", [False, True])
def test_structured_error_field_decodes_details_not_arbitrary_messages(topology_module, encoded):
    nested = {"details": {"reason": "queue_timeout"}}
    body = {"error": {"message": "private-value", "param": json.dumps(nested) if encoded else nested}}
    assert topology_module.error_field(body, "reason") == "queue_timeout"
    assert topology_module.error_field(body, "missing") is None
    assert topology_module.error_field({"message": "{not-json"}, "reason") is None


def test_documentation_and_mock_gate_cover_context_contract():
    import yaml

    doc = (ROOT / "docs/deployment.md").read_text()
    for name in ["STACK", "TOPOLOGY", "PII_GUARDRAIL_MODE", "TOPOLOGY_ENV", "ENV_FILE"]:
        assert name in doc
    config = yaml.safe_load((ROOT / "tests/e2e/litellm-config.topologies.yaml").read_text())
    assert all(item["litellm_params"]["api_base"] == "http://mock-upstream:8080/v1" for item in config["model_list"])
    assert config["general_settings"]["database_url"] == "os.environ/DATABASE_URL"
    assert "deployment_affinity" in config["router_settings"]["optional_pre_call_checks"]
    assert config["router_settings"]["model_group_affinity_config"] == {"glm-5.3-flash": []}
    assert "litellm_guardrails.glm_affinity.guard" in config["litellm_settings"]["callbacks"]
    makefile = (ROOT / "Makefile").read_text()
    assert "$(NER_TEST) proxy" in makefile.split("test-ner-proxy:", 1)[1].split("test-ner-integration:", 1)[0]
    runner = (ROOT / "tests/e2e/ner_integration.py").read_text()
    assert "from deployment_topology_gate import Gate" in runner


def test_production_upgrade_guide_covers_existing_installation_without_reset():
    doc = (ROOT / "docs/upgrades/history.md").read_text()
    migration = doc.split("## Переход production с v0.5.0 на v0.6.0", 1)[1].split("\n## ", 1)[0]
    for fragment in ("4 по 2 CPU / 4 GiB", "24 по 1 CPU / 2 GiB",
                     "2 по 2 CPU / 2 GiB", "12 по 2 CPU / 4 GiB", "32 / 45 с",
                     "git switch --detach v0.6.0", "TOPOLOGY_ENV",
                     "PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS=30", "TRITON_REPLICAS=2",
                     "TRITON_MODEL_INSTANCES=2", "compose config --quiet",
                     "make build STACK=", "make restart STACK=", "make health STACK=",
                     "make metrics STACK=", "повторные `setup`, OAuth-вход и `down -v` не требуются"):
        assert fragment in migration
    catalog = (ROOT / "docs/upgrades/README.md").read_text()
    assert "history.md#переход-production-с-v050-на-v060" in catalog
    for name in ("README.md", "docs/air-gapped.md", "docs/codex-lb.md", "docs/configuration.md"):
        assert "upgrades/README.md" in (ROOT / name).read_text()


def test_deployment_docs_do_not_recommend_replaying_analyzer_503():
    doc = (ROOT / "docs/deployment.md").read_text().split("## Балансировка и диагностика", 1)[1]
    assert "при ошибке соединения или HTTP `502`" in doc
    assert "HTTP `503` Analyzer передаётся без повтора" in doc
    assert "`502` или `503`" not in doc


def test_architecture_describes_current_production_capacity_not_only_functional():
    doc = (ROOT / "docs/architecture.md").read_text()
    assert "30 секунд в functional и 45 секунд в production" in doc
    assert "Каждый Triton проверяется отдельно" in doc
    assert "в production их 12, в functional один" in doc
    assert "Один или два Triton" not in doc


@pytest.fixture
def topology_module():
    module_spec = importlib.util.spec_from_file_location(
        "deployment_topology_gate", ROOT / "tests/e2e/deployment_topology_gate.py",
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


@pytest.fixture
def topology_gate(topology_module):
    return topology_module.Gate


def gate_container(host="127.0.0.1", published="54321", *, running=True, service="nginx"):
    return {"State": {"Running": running},
            "Config": {"Labels": {"com.docker.compose.service": service}},
            "NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": host, "HostPort": published}]}}}


@pytest.mark.parametrize("host,expected", [
    ("127.0.0.1", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"),
    ("", "127.0.0.1"), (None, "127.0.0.1"), ("::", "[::1]"), ("::1", "[::1]"),
])
def test_local_gate_url_uses_inspected_binding_without_compose_port(topology_gate, host, expected):
    context = MagicMock()
    context.containers.return_value = [gate_container(host)]
    assert topology_gate.url(None, context, "nginx", 80) == f"http://{expected}:54321"
    context.compose.assert_not_called()


def test_local_gate_url_skips_stopped_or_different_services(topology_gate):
    context = MagicMock()
    context.containers.return_value = [gate_container(published="1", running=False),
                                       gate_container(published="2", service="litellm"), gate_container()]
    assert topology_gate.url(None, context, "nginx", 80) == "http://127.0.0.1:54321"


@pytest.mark.parametrize("binding", [gate_container("invalid IP"), gate_container(published="0"),
                                      gate_container(published="65536"), gate_container(published="not-a-port")])
def test_invalid_local_gate_binding_fails_explicitly(topology_gate, binding):
    context = MagicMock()
    context.containers.return_value = [binding]
    with pytest.raises(RuntimeError, match="No local published TCP port"):
        topology_gate.url(None, context, "nginx", 80)


@pytest.mark.parametrize("api", ["chat/completions", "responses"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode,expected", [("mask", 200), ("block", 422)])
def test_topology_http_failure_keeps_status_without_disclosing_body(topology_module, monkeypatch, api, stream, mode, expected):
    monkeypatch.setattr(topology_module, "request", lambda *args, **kwargs: (502, "DO_NOT_PRINT_RESPONSE_BODY", {}))
    with pytest.raises(topology_module.HTTPStatusFailure) as failure:
        topology_module.assert_request("http://localhost", mode, api, stream, "sk-private-test")
    assert failure.value.details == {"http_status": 502, "expected_status": expected,
                                     "path": "/v1/" + api, "stream": stream}
    assert failure.value.response_body == b"DO_NOT_PRINT_RESPONSE_BODY"
    assert "DO_NOT_PRINT" not in str(failure.value)
    assert "sk-private-test" not in str(failure.value)


@pytest.mark.parametrize("body", ["Not restored", "+79031234567 <PII_1>", "+79031234567 +79031234568"])
def test_topology_success_status_does_not_weaken_restoration_checks(topology_module, monkeypatch, body):
    monkeypatch.setattr(topology_module, "request", lambda *args, **kwargs: (200, body, {}))
    with pytest.raises(AssertionError):
        topology_module.assert_request("http://localhost", "mask", "responses", False, "sk-private-test")


def make_diagnostic_gate(topology_module, tmp_path, monkeypatch):
    work = tmp_path / "compose-work"
    work.mkdir()
    gate = topology_module.Gate(work)
    gate.result.update(phase="test/production/mask/triton=2", operation="exercise")
    original_mkdtemp = topology_module.tempfile.mkdtemp
    monkeypatch.setattr(topology_module.tempfile, "mkdtemp", lambda **kwargs: original_mkdtemp(dir=tmp_path, **kwargs))
    return gate


def test_topology_failure_evidence_is_private_bounded_and_outlives_cleanup(topology_module, tmp_path, monkeypatch):
    gate = make_diagnostic_gate(topology_module, tmp_path, monkeypatch)
    sentinel = "DO_NOT_PRINT_RESPONSE_BODY"
    row = {"Id": "a" * 64, "Name": "/test-litellm-1", "Image": "sha256:test",
           "Config": {"Labels": {"com.docker.compose.service": "litellm"}, "Env": [sentinel]},
           "State": {"Status": "running", "Health": {"Status": "healthy", "Log": [sentinel]}, "OOMKilled": False},
           "RestartCount": 0, "NetworkSettings": {"Networks": {"test-network": {
               "IPAddress": "172.20.0.2", "GlobalIPv6Address": "", "Aliases": [sentinel]}}}}
    gate.last_context = SimpleNamespace(containers=lambda: [row])
    logs = (sentinel + "\n").encode() * topology_module.DIAGNOSTIC_LOG_BYTES
    collect = MagicMock(return_value=subprocess.CompletedProcess([], 0, stdout=logs, stderr=b""))
    monkeypatch.setattr(topology_module.subprocess, "run", collect)
    response = sentinel * topology_module.DIAGNOSTIC_BODY_BYTES
    failure = topology_module.HTTPStatusFailure(503, 200, response, "/v1/responses", True)
    gate.capture_failure(failure)
    report = gate.result["diagnostics"]
    directory = Path(report["directory"])
    assert directory.parent == tmp_path and directory != gate.directory
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (directory / "response.body").stat().st_size == topology_module.DIAGNOSTIC_BODY_BYTES
    assert (directory / ("a" * 12 + ".log")).stat().st_size == topology_module.DIAGNOSTIC_LOG_BYTES
    assert report["http_failure"]["response_truncated"]
    assert report["containers"][0]["log_truncated"]
    assert report["containers"][0]["addresses"] == {"test-network": {"IPAddress": "172.20.0.2", "GlobalIPv6Address": ""}}
    assert sentinel not in json.dumps(gate.result)
    assert sentinel not in (directory / "state.json").read_text()
    collect.assert_called_once_with(["docker", "logs", "--timestamps", "--tail", "200", "a" * 64],
                                    capture_output=True, timeout=15)
    shutil.rmtree(gate.directory)
    assert (directory / "response.body").is_file()


def test_startup_report_filters_private_logs_and_old_processes(topology_module, tmp_path, monkeypatch, capsys):
    gate = make_diagnostic_gate(topology_module, tmp_path, monkeypatch)
    row = container("presidio-analyzer", "new")
    row.update(RestartCount=0, NetworkSettings={"Networks": {}})
    row["State"].update(Running=False, Status="exited", ExitCode=3,
                        StartedAt="2026-12-16T12:00:01.123456789Z", FinishedAt="2026-12-16T12:00:04Z")
    gate.last_context = SimpleNamespace(containers=lambda: [row])
    event = {"event": "presidio_ner_startup_failed", "phase": "triton_loading",
             "failure_class": "triton_load_failed", "startup_step": "triton_config",
             "startup_cause": "triton_unavailable", "body": "DO_NOT_PRINT"}
    logged = "CRITICAL:analyzer:" + json.dumps(event)
    lines = ["2026-12-16T12:00:01.010Z " + logged,
             '2026-12-16T12:00:02Z {"event":"presidio_ner_startup_begin"}',
             "2026-12-16T12:00:03.123456789Z " + logged,
             "2026-12-16T12:00:03Z DO_NOT_PRINT"]
    collect = subprocess.CompletedProcess([], 0, stdout=b"", stderr="\n".join(lines).encode())
    monkeypatch.setattr(topology_module.subprocess, "run", lambda *a, **kw: collect)
    with pytest.raises(RuntimeError):
        with gate.step("force-recreate"):
            raise RuntimeError("DO_NOT_PRINT")
    gate.capture_failure(RuntimeError("DO_NOT_PRINT"))
    assert gate.result["steps"][-1]["status"] == "failed"
    item, = gate.result["diagnostics"]["containers"]
    assert item["exit_code"] == 3 and item["finished_at"] > item["started_at"]
    begin, failed = item["startup"]
    assert begin["event"] == "presidio_ner_startup_begin"
    assert failed["startup_step"] == "triton_config" and failed["startup_cause"] == "triton_unavailable"
    assert "DO_NOT_PRINT" not in json.dumps(gate.result) + str(capsys.readouterr())
    event.update(phase=["DO_NOT_PRINT"], startup_step="DO_NOT_PRINT", startup_cause={})
    bad = ["2026-12-16T12:00:03Z " + json.dumps(event)]
    unknown, = topology_module.diagnostics.startup_events(bad, item["started_at"])
    assert unknown["startup_step"] == unknown["startup_cause"] == "unknown"
    assert "DO_NOT_PRINT" not in str(unknown)
    assert not topology_module.diagnostics.startup_events(lines, None)


def test_nginx_report_keeps_all_attempts_and_only_generated_ids(topology_module, monkeypatch):
    diagnostics = topology_module.diagnostics
    rid = "a" * 32
    record = (f"2026-12-16T12:00:01Z GATE {rid} chat 200|172.30.0.3:4000, 172.30.0.4:4000|"
              "502, 200|-, 0.003|-, 0.004|0.021, 0.009")
    rows = diagnostics.route_events([record] * 100 + [record.replace(rid, "DO_NOT_PRINT"),
                                    record.replace("chat", "DO_NOT_PRINT")],
                                    {"172.30.0.3": "a"}, {"172.30.0.4": "b"})
    assert len(rows) == 32 and rows[-1]["status"] == 200
    first, second = rows[-1]["attempts"]
    assert first["peer"] == "removed" and first["status"] == 502 and first["connect_s"] is None
    assert second["peer"] == "current" and second["header_s"] == 0.004
    assert "172.30." not in str(rows) and "DO_NOT_PRINT" not in str(rows)
    monkeypatch.setattr(topology_module, "request", lambda *args, **kwargs: (
        502, "DO_NOT_PRINT", {"X-Topology-Request-Id": rid, "Authorization": "DO_NOT_PRINT"}))
    with pytest.raises(topology_module.HTTPStatusFailure) as failed:
        topology_module.assert_request("http://localhost", "mask", "chat/completions", True, "DO_NOT_PRINT")
    assert failed.value.details["request_id"] == rows[-1]["request_id"]
    assert "DO_NOT_PRINT" not in str(failed.value.details)


def test_topology_inspection_failure_preserves_http_evidence(topology_module, tmp_path, monkeypatch):
    gate = make_diagnostic_gate(topology_module, tmp_path, monkeypatch)
    gate.last_context = MagicMock()
    gate.last_context.containers.side_effect = RuntimeError("DO_NOT_PRINT_INSPECT_ERROR")
    gate.capture_failure(topology_module.HTTPStatusFailure(502, 200, "private-body", "/v1/responses"))
    report = gate.result["diagnostics"]
    assert report["status"] == "partial"
    assert report["http_failure"]["http_status"] == 502
    assert report["errors"] == [{"operation": "inspect", "error_type": "RuntimeError"}]
    assert "DO_NOT_PRINT" not in json.dumps(gate.result)


@pytest.mark.parametrize("collection_fails", [False, True])
def test_topology_captures_before_cleanup_without_masking_original_failure(topology_module, tmp_path, monkeypatch, collection_fails):
    gate = make_diagnostic_gate(topology_module, tmp_path, monkeypatch)
    events = []
    failure = topology_module.HTTPStatusFailure(503, 200, "private-body", "/v1/chat/completions")
    monkeypatch.setattr(topology_module.threading, "Thread", MagicMock())
    monkeypatch.setattr(topology_module, "image_id", lambda image: image)
    monkeypatch.setattr(topology_module, "identities", MagicMock(side_effect=failure))

    def capture(exc):
        assert exc is failure
        events.append("capture")
        if collection_fails:
            raise OSError("DO_NOT_PRINT_DIAGNOSTIC_ERROR")

    monkeypatch.setattr(gate, "capture_failure", capture)
    monkeypatch.setattr(gate, "cleanup", lambda: events.append("cleanup"))
    with pytest.raises(topology_module.HTTPStatusFailure) as caught:
        gate.run()
    assert caught.value is failure
    assert events == ["capture", "cleanup"]
    assert gate.result["status"] == "failed"
    if collection_fails:
        assert gate.result["diagnostics"] == {"status": "failed", "error_type": "OSError"}


def test_placeholder_dedup_flag_compose_wiring_and_defaults():
    import yaml

    base = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    litellm_env = dict(
        item.split("=", 1) for item in base["services"]["litellm"]["environment"]
    )
    assert (
        litellm_env["PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS"]
        == "${PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS:-false}"
    )

    class ComposeLoader(yaml.SafeLoader):
        pass

    ComposeLoader.add_constructor("!reset", lambda loader, node: None)
    production = yaml.load(
        (ROOT / "docker-compose.production.yml").read_text(), Loader=ComposeLoader
    )
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS" not in production["services"]["litellm"].get("environment", {})
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS" not in (ROOT / "docker-compose.production.compute.yml").read_text()
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS" not in (ROOT / ".env.compute.example").read_text()
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS" not in (ROOT / "Makefile").read_text()
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS" not in (ROOT / "scripts/setup_env.sh").read_text()


@pytest.mark.skipif(shutil.which("docker") is None, reason="Compose CLI not installed")
@pytest.mark.parametrize("topology", ["functional", "production"])
@pytest.mark.parametrize("flag_value,expected", [(None, "false"), ("false", "false"), ("true", "true")])
def test_resolved_compose_passes_placeholder_dedup_flag_to_litellm(
    tmp_path, monkeypatch, topology, flag_value, expected
):
    env_file = tmp_path / ".env"
    lines = [
        line
        for line in (ROOT / ".env.example").read_text().splitlines()
        if not line.startswith("PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS=")
    ]
    if flag_value is not None:
        lines.append(f"PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS={flag_value}")
    env_file.write_text("\n".join(lines) + "\n")
    monkeypatch.delenv("PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS", raising=False)
    monkeypatch.setenv("TOPOLOGY", topology)
    monkeypatch.setenv("ENV_FILE", str(env_file))
    model = deployment.Context(stack="litellm-presidio").model
    assert (
        model["services"]["litellm"]["environment"]["PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS"]
        == expected
    )
