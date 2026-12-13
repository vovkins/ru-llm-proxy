"""Static checks for pre-egress config/log policy wiring."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_env_compose_and_setup_wire_pre_egress_policy_mode():
    configuration = (ROOT / "docs" / "configuration.md").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    setup_script = (ROOT / "scripts" / "setup_env.sh").read_text()

    assert "`PRE_EGRESS_POLICY_MODE` | `block`" in configuration
    assert "PRE_EGRESS_POLICY_MODE=${PRE_EGRESS_POLICY_MODE:-block}" in compose
    assert 'ensure_key_exists "PRE_EGRESS_POLICY_MODE"' not in setup_script
    assert "docs/configuration.md" in setup_script


def test_litellm_guardrail_info_documents_pre_egress_policy_mode():
    config = (ROOT / "litellm-config.yaml").read_text()

    assert "pre_egress_policy_mode" in config
    assert "PRE_EGRESS_POLICY_MODE" in config
    assert "до анализа Presidio и вызова провайдера" in config


def test_docs_distinguish_pre_egress_policy_from_pii_modes():
    docs = {
        "docs/protection/README.md": (ROOT / "docs/protection/README.md").read_text(),
        "docs/examples.md": (ROOT / "docs" / "examples.md").read_text(),
        "docs/architecture.md": (ROOT / "docs" / "architecture.md").read_text(),
        "docs/monitoring.md": (ROOT / "docs" / "monitoring.md").read_text(),
    }

    for path, text in docs.items():
        assert "PRE_EGRESS_POLICY_MODE" in text, path
        assert "pre_egress_policy_blocked" in text, path

    for path in ("docs/examples.md", "docs/architecture.md", "docs/monitoring.md"):
        assert "исход" in docs[path], path
        assert "полезн" in docs[path], path

    architecture = docs["docs/architecture.md"]
    assert "до `POST /api/v1/analyze`" in architecture
    for path in ("docs/examples.md", "docs/architecture.md"):
        text = docs[path]
        assert "до `POST /api/v1/analyze`" in text, path
    assert "FINAL_PAYLOAD_LEAK_CHECK_MODE" in architecture
    assert "final_payload_leak_check_blocked" in architecture
    assert "docs/examples.md" in (ROOT / "README.md").read_text()
    assert "detail.error" in docs["docs/examples.md"]
    assert "provider_specific_fields.error" in docs["docs/examples.md"]
    assert "error.param.pre_egress_policy" in docs["docs/examples.md"]
    assert "make restart STACK=litellm-presidio" in docs["docs/examples.md"]


def test_static_suite_runs_pre_egress_policy_config_regression():
    makefile = (ROOT / "Makefile").read_text()

    assert "tests/test_pre_egress_policy_config.py" in makefile


def test_pre_egress_proxy_smoke_assets_are_wired():
    makefile = (ROOT / "Makefile").read_text()
    workflow = (ROOT / ".github" / "workflows" / "baseline.yml").read_text()
    script = (ROOT / "tests" / "e2e" / "test_pre_egress_proxy_non_egress.sh").read_text()
    compose = (
        ROOT / "tests" / "e2e" / "docker-compose.pre-egress-proxy.yml"
    ).read_text()
    config = (
        ROOT / "tests" / "e2e" / "litellm-config.pre-egress-proxy.yaml"
    ).read_text()

    assert "test-pre-egress-proxy:" in makefile
    assert "bash tests/e2e/test_pre_egress_proxy_non_egress.sh" in makefile
    assert "bash -n tests/e2e/test_pre_egress_proxy_non_egress.sh" in workflow
    assert "make -n test-pre-egress-proxy" in workflow
    assert "\n  pre-egress-proxy:" in workflow
    assert "\n        run: make test-pre-egress-proxy" in workflow
    assert "mock-upstream" in compose
    assert "PRE_EGRESS_POLICY_MODE=block" in compose
    assert "ANTHROPIC_API_KEY=sk-test-anthropic" in compose
    assert "litellm_guardrails.pii_guardrail.RuPIIGuardrail" in config
    assert "model: anthropic/mock-claude" in config
    assert "/v1/chat/completions" in script
    assert "/v1/responses" in script
    assert "/v1/messages" in script
    assert "blocked-messages-system" in script
    assert "blocked-messages-tool-result" in script
    assert "provider_specific_fields" in script
    assert "pre_egress_policy" in script
    assert "detail.get(\"error\", detail)" in script
    assert "error.get(key)" in script
    assert 'for key in ("message", "type", "code")' in script
    assert "pre_egress_policy_violation" in script
    assert "code == \"422\"" not in script
    assert "provider_requests" in script
    assert "provider_request_paths" in script
    assert "analyzer_requests" in script
