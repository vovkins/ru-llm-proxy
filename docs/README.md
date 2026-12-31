# Документация ru-llm-proxy

Есть адрес и ключ? Начните с [выбора клиента](clients/README.md).
Для новой установки откройте [быстрый старт](../README.md#быстрый-старт).
На работающем сервере начните с [обновления по версии](upgrades/README.md), а не с `setup`.

## Начало работы

| Задача | Руководство |
| --- | --- |
| Выбрать сервер и состав | [Развёртывание](deployment.md) · [Результаты нагрузки](capacity.md) · [Корпоративная сеть](air-gapped.md) |
| Посмотреть запрос и ответ | [Примеры API](examples.md) · [Протоколы, инструменты и история](api.md) |
| Понять, что увидит провайдер | [Защита данных](protection/README.md) · [Архитектура](architecture.md) |
| Найти настройку или значение по умолчанию | [Конфигурация](configuration.md) |

## Эксплуатация

| Задача | Руководство |
| --- | --- |
| Обновить версию, не потеряв данные | [Выбор процедуры](upgrades/README.md) |
| Добавить вычислительный узел | [Подключение B](two-node.md#подключение-b-к-работающему-production) · [Возврат к одному узлу](two-node.md#возврат-к-одному-узлу) |
| Настроить доступ | [Роли и ключи](admin-access.md) · [Ограничения сети](egress-controls.md) |
| Настроить провайдеров | [Маршрутизация GLM](routing.md) · [NOLIM](routing.md#пул-nolim) · [ChatGPT через codex-lb](codex-lb.md) · [Другие провайдеры](../examples/litellm-config.optional-providers.yaml) |
| Проверить состояние и разобрать отказ | [Мониторинг](monitoring.md) · [Поиск по симптомам](troubleshooting.md) · [503](troubleshooting.md#разбор-всплеска-и-http-503) |
| Проверить состав и готовность модели | [Tiny2/Triton](ner-triton.md) |

Команды без `TOPOLOGY` используют functional. Для production сохраняйте
`TOPOLOGY=production`, `STACK`, файлы конфигурации и контекст роли узла.

## Клиенты

[ZCode](clients/zcode.md) · [OpenCode](clients/opencode.md) · [Kilo Code](clients/kilo-code.md) · [Codex](clients/codex.md) · [Claude Code](clients/claude-code.md)

[Сравнение клиентов и способов авторизации](clients/README.md) · [Корпоративный JWT/OIDC](clients/jwt.md)

## Технические материалы

- [Что подтверждают проверки защиты](compliance.md) и [как оценить качество NER](../presidio/evaluation/README.md).
- [Каталог исследований](research/README.md): методики, измерения и история решений по версиям. Это не список настроек для новой установки.
- [Шаблоны Kubernetes](../deploy/kubernetes/egress/README.md) не являются готовой поставкой.

## Правила поддержки

[Локальная проверка, шаблон обращения и подготовка релиза](../CONTRIBUTING.md).

Перед изменением проверьте, кто читатель: пользователь клиента, оператор или разработчик.
Описывайте каждую настройку в справочнике, а в инструкции показывайте действие и результат.
Для сравнений указывайте версию, условия и ограничения. Используйте только синтетические примеры.

| Проверка | Требования |
| --- | --- |
| `make test-static` | Статические и asyncio-тесты на хосте через `PYTHON_LOCAL` |
| `make test` | `test-unit` в Docker и `test-static` |
| `make test-recognizer-api` | Регрессии детекции Analyzer в Docker |
| `make test-egress-security` | Контроль того, что дошло до имитатора провайдера |
| `make test-observability-gates` | Отдельная проверка телеметрии и аудита |
| `make guardrails-smoke STACK=litellm-presidio` | Проверка запущенного состава с реальной моделью и расходом квоты |

Полный перечень команд: `make help`.
