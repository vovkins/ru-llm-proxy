"""Static checks for high-level repository status and client docs."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FINAL_NER_VALIDATION_REVISION = "561fd2cb38667138db829341d2a5c712f5741395"


def test_readme_status_does_not_list_merged_work_as_pending():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    status_section = readme.split("## Статус проекта", 1)[1].split(
        "## Что защищает прокси",
        1,
    )[0]

    assert "В работе / не слито" not in status_section
    assert "PR #22" not in status_section
    assert "PR #23" not in status_section
    assert "#15" not in status_section
    assert "#17" not in status_section
    assert "PR #15" not in status_section
    assert "issue #15" not in status_section
    assert "PR #17" not in status_section
    assert "issue #17" not in status_section
    assert "переиспользуемые Redis/httpx-клиенты защитного обработчика" in status_section
    assert "откалиброванные пороги русскоязычных распознавателей" in status_section


def test_readme_describes_current_inn_policy():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "до слияния #15/#23" not in readme
    assert "PRESIDIO_ANALYZER_DETECT_BARE_INN_BY_CHECKSUM=true" in readme
    assert "12-значный ИНН с корректной контрольной суммой" in readme
    assert "10-значный ИНН требует контекст" in readme


def test_responses_client_docs_match_shipped_glm_bridge_and_retry_contract():
    codex = (ROOT / "docs/clients/codex.md").read_text()
    examples = (ROOT / "docs/examples.md").read_text()
    assert "дополнительный провайдер не нужен" in codex
    assert "`retryable` и `Retry-After`" in codex
    assert "`window_boundary_unresolved` — нет" in codex
    assert "`503` допускает повтор позднее" not in codex
    assert "Полная приёмка текущей серии ещё не завершена" not in codex
    responses = examples.split("## Дополнительный пример OpenAI Responses API", 1)[1].split(
        "## Дополнительный базовый пример Anthropic Messages API", 1)[0]
    assert '"model": "glm-5.3-flash"' in responses
    assert "RESPONSES_MODEL=glm-5.3-flash" in responses


def test_readme_status_does_not_overstate_anthropic_messages_coverage():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    status_section = readme.split("## Статус проекта", 1)[1].split(
        "## Что защищает прокси",
        1,
    )[0]

    assert "Anthropic-compatible `messages[].content`" not in status_section
    assert "базовые текстовые блоки `content` в Anthropic Messages" in status_section


def test_claude_code_docs_do_not_overstate_basic_auth_smoke():
    docs = (ROOT / "docs" / "clients" / "claude-code.md").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    examples = (ROOT / "docs" / "examples.md").read_text(encoding="utf-8")

    assert "полноценный шлюз Claude Code пока не считается полностью проверенным" in docs
    assert "Что сейчас валидируется" in docs
    assert "POST /v1/messages?beta=true" in docs
    assert "потоковых SSE-ответов" in docs
    assert "anthropic-version" in docs
    assert "anthropic-beta" in docs
    assert "базовая быстрая проверка авторизации Anthropic Messages" in docs
    assert "не проверяет параметр `?beta=true` Claude Code" in docs
    assert "быструю проверку шлюза Claude Code" in docs
    assert "базовые проверки протоколов `/v1`" in readme
    assert "Дополнительный базовый пример Anthropic Messages API" in examples
    assert "Полный контракт шлюза для Claude Code строже этого примера" in examples


def test_ner_migration_docs_describe_the_final_clean_cpu_validation():
    validation = (
        ROOT / "docs" / "research" / "ner-migration-cold-validation.md"
    ).read_text(encoding="utf-8")
    observations = (
        ROOT / "docs" / "research" / "ner-migration-candidate-observations.md"
    ).read_text(encoding="utf-8")
    coverage = (
        ROOT / "docs" / "research" / "ner-migration-test-coverage.md"
    ).read_text(encoding="utf-8")

    assert FINAL_NER_VALIDATION_REVISION in validation
    assert FINAL_NER_VALIDATION_REVISION in observations
    assert "рабочее дерево при оценке модели: чистое" in validation
    assert "`2.13.0+cpu`" in validation
    assert "1 065 241 489 байт" in validation
    assert "## Историческое сравнение" in validation
    assert "HF с CUDA-зависимостями" in validation
    assert "локальные изменения задачи #67 присутствовали" not in validation
    assert "Блокирующих дефектов не обнаружено" not in validation
    assert "26935215590cbcf0789c5ed7a7a73d7d9c017dcd" not in validation
    assert "3 890 657 113 байт" not in observations
    for stale_count in (
        "138 тестов",
        "352 теста",
        "194 теста",
        "289 тестов",
        "3 детерминированных теста",
    ):
        assert stale_count not in validation
        assert stale_count not in coverage


def test_ner_migration_research_links_resolve():
    research_dir = ROOT / "docs" / "research"

    for path in (
        research_dir / "ner-migration-candidate.md",
        research_dir / "ner-migration-candidate-observations.md",
        research_dir / "ner-migration-test-coverage.md",
        research_dir / "ner-migration-cold-validation.md",
        ROOT / "presidio" / "evaluation" / "reports" / "huggingface-candidate.json",
    ):
        assert path.is_file(), f"missing NER migration artifact: {path}"


def test_tiny2_current_status_preserves_owner_acceptance_and_limits():
    for name in ("README.md", "docs/architecture.md", "docs/deployment.md", "docs/ner-triton.md", "docs/compliance.md"):
        content = (ROOT / name).read_text(encoding="utf-8")
        assert "ещё не принят" not in content
        assert "Приёмка качества остаётся за владельцем" not in content
        assert "ограничени" in content
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "Целевой механизм NER — Tiny2/Triton на CPU" in readme
    assert "ёмкость 400 пользователей на целевом сервере ещё не подтверждена" in readme
    quality = (ROOT / "docs/research/tiny2-quality-comparison.md").read_text(encoding="utf-8")
    current = quality.split("<summary>История Э9", 1)[0]
    assert "Переход принят владельцем с ограничениями" in current
    assert "tests/fixtures/ner-model-limitations.json" in current
    assert "не участвует в рабочем маскировании" in current
    assert "94 неполностью закрытых значения" in current
    assert "сырые TP/FP/FN остаются неизменными" in current
    assert "T01" in current and "CANCEL-OBS-01" in current and "LIVE04" in current
    assert "Переход не принят: есть подтверждённые пропуски" in quality
    compliance = (ROOT / "docs/compliance.md").read_text(encoding="utf-8")
    assert "Строгий набор кандидата PR #109 пока неуспешен" not in compliance
    assert "20 известных ухудшений покрытия" in compliance
    coverage = (ROOT / "docs/research/ner-migration-test-coverage.md").read_text(encoding="utf-8")
    assert "Владелец принял переход" in coverage
    assert "18 отклонений" in coverage and "20 известных ухудшений покрытия" in coverage


def test_current_entry_points_distinguish_release_and_topology():
    catalog = (ROOT / "docs/upgrades/README.md").read_text()
    assert "releases/latest" in catalog
    assert "deployment.md#миграция-postgresql-litellm" in catalog
    assert "deployment.md#возврат-к-одному-узлу" in catalog
    assert "Старый образ не откатывает схему БД" in catalog
    monitoring = (ROOT / "docs/monitoring.md").read_text()
    assert "вернуть прежний тег или digest и пересоздать" not in monitoring
    assert "глобальный обзор" in monitoring
    assert "metadata.error_information" in monitoring


def test_getting_started_and_recovery_contracts():
    readme = (ROOT / "README.md").read_text()
    assert readme.index("RU_LLM_PROXY_TOKEN:?") < readme.index("Authorization: Bearer")
    for name in ("examples.md", "monitoring.md"):
        assert "make guardrails-list" not in (ROOT / "docs" / name).read_text().splitlines()
    clients = (ROOT / "docs/clients/README.md").read_text()
    assert "GLM" in clients and "previous_response_id" in clients
    assert "Базовый состав требует добавленной модели" not in clients
    architecture = (ROOT / "docs/architecture.md").read_text()
    assert "A+B" in architecture
    assert "резервное правило" in architecture
    assert "Неоднозначная граница конкретного текста отклоняет" not in architecture
    assert "30 с в functional и 45 с в production" in (ROOT / ".env.example").read_text()
