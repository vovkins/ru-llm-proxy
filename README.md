# ru-llm-proxy

Прокси между приложениями и внешними языковыми моделями. Перед отправкой
запроса он ищет персональные данные и служебные секреты, в том числе в
русскоязычном тексте и аргументах инструментов. Пользователь получает свой
ключ с лимитами, ключи провайдеров остаются на сервере.

[Подключить клиент](docs/clients/README.md) · [Установить в production](docs/deployment.md) · [Обновить](docs/upgrades/README.md) · [Разобрать 503](docs/troubleshooting.md#разбор-всплеска-и-http-503) · [Все руководства](docs/README.md)

## Как это работает

Пример с вымышленным адресом, который распознан как `EMAIL_ADDRESS`:

| Этап | MASK | BLOCK |
| --- | --- | --- |
| Клиент отправляет | `Напиши на demo@example.test` | Тот же запрос |
| Провайдер получает | `Напиши на <EMAIL_ADDRESS_1>` | Запрос не отправляется |
| Клиент получает | `Пишу на demo@example.test`, если модель вернула `Пишу на <EMAIL_ADDRESS_1>` | HTTP 422, `pii_blocked` |

Режим задаёт администратор. Маски восстанавливаются, только если модель
возвращает их без изменений. Распознавание не гарантирует полного покрытия:
возможны пропуски и лишние маски. Другие защитные политики могут отклонить
запрос даже в MASK. [Классы данных и примеры](docs/examples.md).

## Быстрый старт

Есть ключ прокси? Перейдите к [настройке приложений](docs/clients/README.md).
Ниже новый локальный стенд с GLM. Для действующей установки
[сначала выберите версию](docs/upgrades/README.md).

Нужны Docker с Compose 2.24+, GNU Make, Python 3.9+, Bash, curl, jq и два ключа
Z.AI Coding Plan. В [GitHub Releases](https://github.com/vovkins/ru-llm-proxy/releases/latest)
выберите тег. Без указания тега Git загрузит ветку разработки.

```bash
read -r -p "Тег выпуска: " RELEASE
git clone --branch "${RELEASE:?Укажите тег}" https://github.com/vovkins/ru-llm-proxy.git
cd ru-llm-proxy
make setup STACK=litellm-presidio
```

Заполните `ZAI_API_KEY` и `ZAI_API_KEY_2` в созданном `.env`. Не публикуйте
его. Первая сборка скачивает образы, веса Tiny2 и зависимости. Для
[корпоративного прокси](docs/air-gapped.md) подготовьте сертификаты до сборки.

```bash
make build
make up STACK=litellm-presidio
make health STACK=litellm-presidio
```

Продолжайте только после успешного `health`. В локальном профиле работает
по одному экземпляру LiteLLM, Analyzer и Triton на CPU.

## Первый запрос

Создайте [пользовательский ключ](docs/admin-access.md) в UI или локально:

```bash
make virtual-key-create STACK=litellm-presidio \
  KEY_ALIAS=local-client MODELS=standard,zai DURATION=30d
```

Команда печатает `RU_LLM_PROXY_TOKEN=...`, но не задаёт переменную оболочки.
Введите только значение после `=`. Не используйте `LITELLM_MASTER_KEY`.
Следующий запрос обращается к внешней модели и расходует квоту.

```bash
read -rs -p "Ключ прокси: " RU_LLM_PROXY_TOKEN
printf '\n'
export RU_LLM_PROXY_TOKEN
: "${RU_LLM_PROXY_TOKEN:?Введите пользовательский ключ}"
curl -sS -i http://localhost:4000/v1/chat/completions \
  -H "Authorization: Bearer $RU_LLM_PROXY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"model":"glm-5.3-flash","messages":[{"role":"user","content":"Скажи привет"}]}'
```

Ожидайте HTTP 200 и текст в `choices[0].message.content`. Этот запрос проверяет
доступ, а не качество маскирования. [Проверки защиты](docs/compliance.md)
показывают, что действительно получает тестовый провайдер.

## Возможности и ограничения

- [Примеры API](docs/examples.md): Chat Completions, Responses и Messages,
  включая SSE. Поддержка Messages не означает полную совместимость Claude Code.
- [GLM](docs/routing.md) входит в базовый состав. [ChatGPT через codex-lb](docs/codex-lb.md)
  подключается отдельно.
- [Архитектура](docs/architecture.md): Tiny2/Triton на CPU, правила Presidio,
  временные сопоставления в Redis, один сервер или A+B.
- [Конфигурация](docs/configuration.md): `PII_GUARDRAIL_FAILURE_MODE=fail_closed`
  по умолчанию. Перегрузка `analyzer_overloaded` блокирует запрос независимо от настройки.
- [Мониторинг](docs/monitoring.md): `/metrics` открыт без ключа LiteLLM API.
  Ограничьте сетевой доступ к метрикам, UI и служебным портам.
- [Сетевые ограничения](docs/egress-controls.md): внешние провайдеры,
  внутренние зависимости и границы шаблонов Kubernetes.

## Помощь и участие

[Сообщить о проблеме](https://github.com/vovkins/ru-llm-proxy/issues):
укажите версию, API, статус, время и `request_id`, если он есть. Приложите
синтетический пример, не исходный запрос, секреты или дамп журналов.
[Шаблон обращения](CONTRIBUTING.md#сообщить-об-ошибке) · [Как внести изменение](CONTRIBUTING.md).

## Лицензия

MIT. [Уведомления о сторонних компонентах](THIRD_PARTY_NOTICES.md).
