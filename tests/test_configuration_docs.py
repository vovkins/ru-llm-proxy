"""Static checks for grouped environment variable documentation."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


EXPECTED_DOCUMENTED_ENV = {
    # Provider keys
    "ZAI_API_KEY",
    "ZAI_API_KEY_2",
    "OPENAI_NOLIM_ENABLED",
    "OPENAI_NOLIM_BASE_URL",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_BYOK_API_KEY",
    # Admin and storage
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "UI_USERNAME",
    "UI_PASSWORD",
    "DISABLE_ADMIN_UI",
    "JWT_PUBLIC_KEY_URL",
    "JWT_AUDIENCE",
    "LITELLM_PORT",
    "LITELLM_DB_URL",
    "DATABASE_URL",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "REDIS_HOST",
    "REDIS_PORT",
    "REDIS_URL",
    "PROMETHEUS_MULTIPROC_DIR",
    # Optional codex-lb integration
    "CODEX_LB_POSTGRES_PASSWORD",
    "CODEX_LB_API_KEY",
    "CODEX_LB_PORT",
    "CODEX_LB_METRICS_PORT",
    "CODEX_LB_DATA_DIR",
    "CODEX_LB_DATABASE_URL",
    "CODEX_LB_DASHBOARD_AUTH_MODE",
    "CODEX_LB_METRICS_ENABLED",
    "CODEX_LB_TELEMETRY_ENABLED",
    "CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED",
    "CODEX_LB_UPSTREAM_STREAM_TRANSPORT",
    # Isolated corporate environment
    "NGINX_HTTP_PORT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "PIP_INDEX_URL",
    "PIP_TRUSTED_HOST",
    "PIP_PROXY",
    "PYTORCH_INDEX_URL",
    "NER_MODEL_PROXY",
    "NER_DYNAMIC_SEQUENCE",
    # Analyzer and recognizers
    "PRESIDIO_ANALYZER_URL",
    "PRESIDIO_ANALYZER_PORT",
    "PRESIDIO_ANALYZER_WORKERS",
    "PRESIDIO_ANALYZER_CONCURRENCY_LIMIT",
    "PRESIDIO_ANALYZER_QUEUE_LIMIT",
    "PRESIDIO_ANALYZER_QUEUE_TIMEOUT_SECONDS",
    "PRESIDIO_ANALYZER_NER_BATCH_SIZE",
    "PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING",
    "PRESIDIO_ANALYZER_TRITON_TIMEOUT_SECONDS",
    "TRITON_REPLICAS",
    "TRITON_MODEL_INSTANCES",
    "TRITON_CPUS",
    "TRITON_MEMORY",
    "PRESIDIO_ANALYZER_DETECT_BARE_INN_BY_CHECKSUM",
    "PRESIDIO_ANALYZER_INTERNAL_DOMAIN_SUFFIXES",
    "PRESIDIO_ANALYZER_DETECT_PUBLIC_IPS",
    # Guardrail policy
    "PII_GUARDRAIL_MODE",
    "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS",
    "PII_GUARDRAIL_FAILURE_MODE",
    "PII_MAPPING_TTL_SECONDS",
    "PRE_EGRESS_POLICY_MODE",
    "FINAL_PAYLOAD_LEAK_CHECK_MODE",
    "FINAL_PAYLOAD_LEAK_CHECK_CANARIES",
    "DICTIONARY_SUBSTITUTIONS_ENABLED",
    "DICTIONARY_SUBSTITUTIONS_FILE",
    "DICTIONARY_SUBSTITUTIONS_JSON",
    "DICTIONARY_SUBSTITUTIONS_FAILURE_MODE",
    "SYNTHETIC_PII_ALLOWLIST_MODE",
    "SYNTHETIC_PII_ALLOWLIST_JSON",
    "REGULATED_TOPIC_POLICY_MODE",
    "REGULATED_TOPIC_POLICY_EXTRA_RULES_JSON",
    # Guardrail dependency clients
    "PII_GUARDRAIL_REDIS_MAX_CONNECTIONS",
    "PII_GUARDRAIL_REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS",
    "PII_GUARDRAIL_REDIS_SOCKET_TIMEOUT_SECONDS",
    "PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS",
    "PII_GUARDRAIL_ANALYZER_CONNECT_TIMEOUT_SECONDS",
    "PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS",
    "PII_GUARDRAIL_ANALYZER_MAX_KEEPALIVE_CONNECTIONS",
    # Client and smoke helpers
    "RU_LLM_PROXY_TOKEN",
    "RU_LLM_PROXY_URL",
    "OIDC_JWT",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_CUSTOM_HEADERS",
    "LITELLM_URL",
    "API_URL",
    "ENV_FILE",
    "CHAT_MODEL",
    "DENIED_MODEL",
    "RESPONSES_MODEL",
    "MESSAGES_MODEL",
    "REQUIRE_ALL_PROTOCOLS",
    "ROUTING_SMOKE_MODEL",
    "LITELLM_ROUTING_TEST_KEY",
    "ANALYZER_URL",
    "CURL_CONNECT_TIMEOUT",
    "CURL_MAX_TIME",
    "SMOKE_RUN_ID",
    "SMOKE_PII_MARKER",
    "PRE_EGRESS_PROXY_PORT",
    "PRE_EGRESS_PROXY_PROJECT",
    "FINAL_LEAK_PROXY_PORT",
    "FINAL_LEAK_PROXY_PROJECT",
    # Virtual-key helper
    "KEY_ALIAS",
    "MODELS",
    "DURATION",
    "BUDGET_DURATION",
    "MAX_BUDGET",
    "RPM_LIMIT",
    "TPM_LIMIT",
    "USER_ID",
    "TEAM_ID",
    "METADATA_JSON",
    # Internals
    "PYTHONPATH",
    "PYTHONDONTWRITEBYTECODE",
    "PORT",
    "PYTHON_LOCAL",
    "PYTEST",
    "PYTEST_DOCKER_FLAGS",
}


QUICK_START_ENV = {
    "ZAI_API_KEY",
    "ZAI_API_KEY_2",
    "LITELLM_MASTER_KEY",
    "LITELLM_SALT_KEY",
    "UI_USERNAME",
    "UI_PASSWORD",
    "DISABLE_ADMIN_UI",
    "POSTGRES_PASSWORD",
    "LITELLM_DB_URL",
    "CODEX_LB_POSTGRES_PASSWORD",
    "CODEX_LB_API_KEY",
    "CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED",
    "NGINX_HTTP_PORT",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "PIP_INDEX_URL",
    "PIP_TRUSTED_HOST",
    "PIP_PROXY",
    "PYTORCH_INDEX_URL",
    "NER_MODEL_PROXY",
    "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS",
}


def _read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_configuration_reference_documents_expected_env_vars():
    configuration = _read("docs/configuration.md")

    for name in EXPECTED_DOCUMENTED_ENV:
        assert f"`{name}`" in configuration, name

    for heading in (
        "## Пул GLM-провайдеров по умолчанию",
        "## Примеры дополнительных провайдеров",
        "## Административный интерфейс LiteLLM и секреты",
        "## Запуск и хранилища LiteLLM",
        "## Пул ChatGPT OAuth-подписок codex-lb",
        "## Изолированная корпоративная среда",
        "## Сервис Presidio Analyzer",
        "## Калибровка распознавателей",
        "## Политики защитного слоя",
        "## Словарные подстановки",
        "## Список разрешённых синтетических персональных данных",
        "## Политика регулируемых тем",
        "## Клиенты зависимостей защитного слоя",
        "## Закреплённая модель NER",
        "## Клиентские токены и локальные руководства",
        "## Быстрые проверки и диагностика",
        "## Вспомогательный скрипт для пользовательских ключей",
        "## Внутренние переменные разработки и контейнеров",
    ):
        assert heading in configuration


def test_docs_index_maps_reader_tasks_to_canonical_docs():
    docs_index = _read("docs/README.md")

    for required in (
        "## Начало работы",
        "## Эксплуатация",
        "## Клиенты",
        "## Технические материалы",
        "## Правила поддержки",
        "(configuration.md)",
        "(architecture.md)",
        "(examples.md)",
        "(monitoring.md)",
        "(compliance.md)",
    ):
        assert required in docs_index

    readme = _read("README.md")
    assert "docs/README.md" in readme
    assert len(readme.splitlines()) < 230


def test_provider_wait_and_upgrade_instructions_match_both_profiles():
    configuration = _read('docs/configuration.md')
    deployment = _read('docs/deployment.md')
    assert 'router_settings.timeout: 600' in configuration
    assert 'router_settings.timeout: 600' in deployment
    assert 'всех LiteLLM-реплик' in deployment
    assert 'нового образа каждого Analyzer' in deployment
    assert '240 секунд' in deployment and '1500 секунд' in deployment
    assert 'Число повторов не увеличено' in configuration
    assert 'LiteLLM задаёт 60 секунд' not in configuration
    assert 'провайдера 60 секунд не меняется' not in deployment


def test_quick_start_env_example_stays_minimal_and_grouped():
    env_example = _read(".env.example")
    env_names = {
        line.split("=", maxsplit=1)[0]
        for line in env_example.splitlines()
        if line and not line.startswith("#") and "=" in line
    }

    for name in QUICK_START_ENV:
        assert name in env_names

    for name in EXPECTED_DOCUMENTED_ENV - QUICK_START_ENV:
        assert name not in env_names, name

    assert "Полный сгруппированный справочник: docs/configuration.md" in env_example
    assert "# === Пул GLM-провайдера по умолчанию ===" in env_example
    assert "# === Административный доступ LiteLLM и секреты ===" in env_example
    assert "# === Постоянное состояние LiteLLM ===" in env_example
    assert "# === Пул ChatGPT OAuth-подписок codex-lb ===" in (
        env_example
    )


def test_primary_docs_link_to_configuration_reference():
    for path in (
        "README.md",
        "docs/examples.md",
        "docs/architecture.md",
        "docs/monitoring.md",
    ):
        assert "configuration.md" in _read(path), path


def test_compose_defaults_use_fail_closed_and_optional_provider_keys_are_quiet():
    compose = _read("docker-compose.yml")
    guardrail = _read("litellm_guardrails/pii_guardrail.py")

    assert "PII_GUARDRAIL_FAILURE_MODE=${PII_GUARDRAIL_FAILURE_MODE:-fail_closed}" in compose
    assert "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS=${PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS:-false}" in compose
    assert 'os.getenv("PII_GUARDRAIL_FAILURE_MODE", "fail_closed")' in guardrail
    assert 'os.getenv(\n    "PII_GUARDRAIL_DEDUPLICATE_PLACEHOLDERS",\n    "false",\n)' in guardrail
    assert "OPENAI_API_KEY=${OPENAI_API_KEY:-}" in compose
    assert "ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY:-}" in compose
    assert "REDIS_URL=${REDIS_URL:-redis://redis:6379}" in compose
    assert "DEEPPAVLOV_NER_REQUIRED" not in compose


def test_analyzer_uses_the_single_pinned_export_without_local_execution():
    requirements = _read("presidio/requirements-analyzer.txt")
    cpu_requirements = _read("presidio/requirements-export-cpu.txt")
    manifest = _read("presidio/model_manifest.json")
    dockerfile = _read("presidio/Dockerfile")
    makefile = _read("Makefile")
    e2e = _read("tests/e2e/test_e2e.sh")

    assert "transformers==" not in requirements
    assert "torch==2.13.0+cpu" in cpu_requirements
    assert "--index-url" not in cpu_requirements
    assert "download.pytorch.org/whl/cpu" in dockerfile
    assert "torch>=" not in requirements
    assert "Katerina-Bir/rubert-tiny2-secret-detection" in manifest
    assert "bab931a08b416c1d9bf12fcb404fb3697150aaa7" in manifest
    assert "HF_HUB_OFFLINE=1" in dockerfile
    assert "DEEPPAVLOV" not in dockerfile
    assert "offline_probe" in _read("tests/e2e/model_smoke.py")
    assert '"--network", "none"' in _read("tests/e2e/ner_test_support.py")
    assert "test-hf-model" in makefile
    assert "ner-tiny2-candidate" in makefile
    assert "ner-migration-baseline.md" not in makefile
    deployment = _read("scripts/deployment.py")
    assert 'data.get("ner_state") == "ready"' in deployment
    assert 'data.get("ner_warmed_up") is True' in deployment
    assert 'context.health(' in deployment
    assert '"ner_state":"ready"' in e2e
    assert '"ner_warmed_up":true' in e2e


def test_setup_env_only_backfills_quick_start_values():
    setup = _read("scripts/setup_env.sh")

    assert "docs/configuration.md" in setup
    assert 'ensure_key_exists "DISABLE_ADMIN_UI" "False"' in setup
    assert 'ensure_secret "ZAI_API_KEY_2" "***" "" || true' in setup

    for name in EXPECTED_DOCUMENTED_ENV - QUICK_START_ENV:
        assert f'ensure_key_exists "{name}"' not in setup, name
