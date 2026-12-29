# Мониторинг и эксплуатация

Для разбора конкретного отказа начните с [диагностики по симптому](troubleshooting.md).
Для выбора нагрузки используйте [измерения на одном и двух серверах](capacity.md).

Документ предназначен для команды эксплуатации. Настройки перечислены в
[configuration.md](configuration.md), доказательные проверки — в
[compliance.md](compliance.md).

## Что контролировать

Мониторинг должен отвечать на ключевые вопросы:

- живы ли LiteLLM, Analyzer, Triton, Redis и PostgreSQL, а в расширенном составе
  также `codex-lb` и его отдельная база;
- находится ли обязательная NER-модель в состоянии `ready`;
- выполняются ли защитные политики и нет ли безопасных отказов;
- не растут ли очередь и задержка Analyzer;
- стабилен ли выбор провайдера модели;
- защищены ли административные маршруты и аудируются ли действия операторов.

Интерфейс LiteLLM помогает администрировать прокси, но не заменяет Prometheus,
структурированные журналы и синтетические проверки.

## Контуры проверки

| Контур | Команда | Что доказывает |
| --- | --- | --- |
| Безопасность исходящего запроса | `make test-egress-security` | Исходные проверочные значения не попали имитируемому провайдеру; заблокированный запрос не создал исходящий вызов |
| Наблюдаемость | `make test-observability-gates` | События и статусы проверяются отдельно от перехвата исходящего запроса |
| Живой провайдер | `make guardrails-smoke`, `make test-e2e`, `make routing-smoke` | Работает реальный путь LiteLLM; такой тест сам по себе не доказывает отсутствие утечки |

Полная матрица: [docs/compliance.md](compliance.md). Сетевые ограничения:
[docs/egress-controls.md](egress-controls.md) и
[`deploy/kubernetes/egress`](../deploy/kubernetes/egress).

## Состояние сервисов

```bash
make health STACK=litellm-presidio
```

Команда проверяет Docker-состояние каждого ожидаемого контейнера, политику
каждого LiteLLM и прогрев каждого Analyzer. Для production указывайте
`TOPOLOGY=production` и тот же `TOPOLOGY_ENV`, что при запуске. Для расширенного состава отдельно
проверьте `curl -fsS http://localhost:2455/health/ready`. В изолированной
корпоративной конфигурации
этот запрос проходит через общий Nginx и одновременно проверяет его маршрут к
`codex-lb`.

| Сервис | Проверка | Рабочее состояние |
| --- | --- | --- |
| LiteLLM | `GET /health/liveliness` | HTTP 200 без API-ключа и вызова модели |
| Analyzer | `GET /api/v1/health` | `status=ok`, `ner_state=ready`, `ner_warmed_up=true` |
| Каждый Triton | Внутренний `/v2/models/tiny2/versions/1/ready` и проверка `/config` | HTTP 200 и совпадение доверенного комплекта сборки |
| PostgreSQL | `pg_isready` | Принимает соединения |
| Redis | `redis-cli ping` | `PONG` |
| `codex-lb` | `GET /health/ready` | HTTP 200; база и обязательные компоненты готовы |
| PostgreSQL `codex-lb` | `pg_isready -U codex_lb -d codex_lb` | Принимает соединения |

`GET /health` LiteLLM может обращаться к моделям и не используется как проверка
живости. Health Analyzer также возвращает ревизию NER, снимок `capacity` и
безопасные сведения о CPU-профиле, точности и движке Triton.

Перегрузка Analyzer возвращает `503 analyzer_overloaded`. Событие
`pii_guardrail_analyzer_overloaded` и метрика
`ru_pii_guardrail_fail_closed_total{operation="analyzer_overloaded"}` означают,
что запрос остановлен. Перегрузка всегда приводит к fail-closed независимо от
`PII_GUARDRAIL_FAILURE_MODE`. Процессы Analyzer имеют отдельные очереди,
токенизаторы и spaCy, а вычислительные копии ONNX находятся в Triton.
Число процессов Analyzer, контейнеров Triton и исполнений модели внутри
Triton меняется независимо и требует сквозных измерений.

В production Nginx передаёт HTTP 503 Analyzer без автоматического повтора
и не исключает реплику только из-за этого статуса. Сохраняются причина
`queue_full`/`queue_timeout` и `Retry-After`, рассчитанный Analyzer;
увеличение очереди само по себе не увеличивает пропускную способность.
Ошибка соединения или HTTP 502 по-прежнему допускает ограниченное переключение
на другой экземпляр (до двух попыток).

Это относится и к настоящему HTTP 503 о неготовности NER: ответ не скрывается
успехом другой реплики. Поэтому контролируйте готовность **каждого** Analyzer
и Triton через `make health` и метрики; успешный ответ балансируемого адреса
не означает, что все экземпляры исправны. При постоянной ошибке конкретного
экземпляра устраните причину или выведите его из работы. Измерения и ограничения
правки: [A/B Nginx](research/production-nginx-ab.md).

Ошибка контракта модели защёлкивает `ner_state=failed` до перезапуска.
Временный сетевой отказ допускает ограниченное автоматическое восстановление
с проверкой того же комплекта и контрольным вычислением. Analyzer не переходит
к одним регулярным распознавателям; пользовательский POST не повторяется.

`make health` проверяет каждый Triton отдельно, даже если другой экземпляр
продолжает отвечать через Nginx. `make metrics` выводит метрики с именами
контейнеров: Triton на внутреннем `8002`, Analyzer на `5001`, LiteLLM на `4000`.
Порты Triton не опубликованы на хост. Сборщик Prometheus должен обращаться к
каждому контейнеру во внутренней сети; балансируемый адрес не даёт суммы метрик.

Недоступность HTTP-соединения с Analyzer и хранилища таблиц замен также
возвращается клиенту как временная ошибка `503` с `Retry-After: 1`. В режиме
`fail_closed` запрос не передаётся провайдеру без завершённого анализа и
сохранённой таблицы замен.

## Prometheus

LiteLLM настроен так:

```yaml
litellm_settings:
  callbacks: [prometheus]
  require_auth_for_metrics_endpoint: false
  drop_params: true
```

Маршруты:

- LiteLLM: `http://localhost:4000/metrics`;
- Analyzer: `http://localhost:5001/metrics`;
- `codex-lb`: `http://localhost:9090/metrics` в расширенном составе.

Эти маршруты открыты без клиентского или служебного ключа. В промышленной среде
разрешайте доступ только Prometheus через сервисную сеть, межсетевой экран или
сетевую политику.

```yaml
scrape_configs:
  - job_name: ru-llm-proxy
    static_configs:
      - targets: ["ru-llm-proxy:4000"]
  - job_name: presidio-analyzer
    static_configs:
      - targets: ["presidio-analyzer:5001"]
  - job_name: codex-lb
    static_configs:
      - targets: ["codex-lb:9090"]
```

Последнюю задачу сбора добавляйте только при запуске состава с `codex-lb`.
Prometheus должен быть подключён к сети `codex-lb-proxy`; иначе используйте
опубликованный порт `9090` на внутреннем адресе сервера. К сети базы
`codex-lb-database` Prometheus не подключайте.

Пример статических целей выше относится к functional. В production Nginx
балансирует `/metrics`, поэтому его ответ показывает только одну выбранную
реплику. Используйте обнаружение контейнеров Docker или перечислите отдельные
адреса LiteLLM:4000 и Analyzer:5001 в их сервисной сети. Собирайте все реплики,
сохраняйте метку экземпляра и суммируйте счётчики в запросах Prometheus, а не
на балансировщике. Пересоздание контейнеров меняет их адреса.
`make metrics ... TOPOLOGY=production` проверяет каждую реплику через Docker.

Локальная проверка:

```bash
make metrics STACK=litellm-presidio
make monitor-smoke STACK=litellm-presidio
```

Эти команды проверяют LiteLLM, защитный слой и Analyzer. Метрики `codex-lb`
проверяйте отдельным запросом к `http://localhost:9090/metrics`.

### LiteLLM и маршрутизация

| Метрика | Назначение |
| --- | --- |
| `litellm_proxy_total_requests_metric_total` | Входящие запросы |
| `litellm_proxy_failed_requests_metric_total` | Ошибки прокси |
| `litellm_deployment_total_requests_total` | Нагрузка по провайдерам моделей |
| `litellm_deployment_success_responses_total` | Успешные ответы провайдеров |
| `litellm_deployment_failure_responses_total` | Ошибки провайдеров |
| `litellm_request_total_latency_metric_*` | Полная задержка прокси |
| `litellm_llm_api_latency_metric_*` | Задержка провайдера |
| `litellm_total_tokens_metric_total` | Токены |
| `litellm_callback_logging_failures_metric_total` | Ошибки наблюдаемости LiteLLM |

`make routing-smoke` отправляет два запроса одним ключом и сравнивает
`x-litellm-model-id`. Для постоянной синтетической проверки используйте отдельный
пользовательский ключ. Рост ошибок по одному провайдеру модели может законно
привести к выбору другого; `model_info.id` должны оставаться стабильными.

### codex-lb

[Управление подписками и резервные копии](codex-lb.md).
Штатные метрики `codex-lb` дополняют, но не заменяют метрики LiteLLM:

| Метрика | Назначение |
| --- | --- |
| `codex_lb_requests_total` | HTTP-запросы по маршруту и статусу |
| `codex_lb_request_duration_seconds_*` | Задержка API `codex-lb` |
| `codex_lb_upstream_requests_total` | Результаты вызовов по внутреннему идентификатору подписки |
| `codex_lb_upstream_request_duration_seconds_*` | Задержка OpenAI |
| `codex_lb_active_connections` | Активные соединения |
| `codex_lb_rate_limit_hits_total` | Ограничения частоты и квоты |
| `codex_lb_circuit_breaker_state` | Состояние автоматического выключателя зависимостей |
| `codex_lb_accounts_total` | Число подписок по состоянию |

Набор метрик может меняться между выпусками, поэтому после обновления проверяйте
живой `/metrics` и панели. Метка `account_id` является внутренним техническим
идентификатором; не связывайте её с адресом электронной почты в Prometheus.

### Защитный обработчик

| Метрика | Метки | Назначение |
| --- | --- | --- |
| `ru_pii_guardrail_pre_calls_total` | `result` | Итог проверок до провайдера |
| `ru_pii_guardrail_post_calls_total` | `result` | Итог восстановления или очистки сопоставления после ошибки провайдера |
| `ru_upstream_streams_total` | `api`, `outcome` | Итог каждой исходящей SSE-попытки, включая запросы без замен |
| `ru_upstream_stream_cleanup_errors_total` | `api` | Ошибки и тайм-ауты закрытия принадлежащих запросу HTTP-ответов |
| `ru_pii_guardrail_entities_detected_total` | `entity_type` | Найденные сущности |
| `ru_pii_guardrail_blocked_total` | `entity_type` | Блокировки PII |
| `ru_pii_guardrail_fail_open_total` | `operation` | Небезопасное продолжение после ошибки |
| `ru_pii_guardrail_fail_closed_total` | `operation` | Остановленные после ошибки запросы |
| `ru_pii_guardrail_analyzer_latency_seconds_*` | нет | HTTP-задержка Analyzer |
| `ru_pii_guardrail_preprocessing_duration_seconds_*` | `outcome` | Суммарное время до провайдера: `success`, `failure`, `timeout`, `cancelled`; включает очистку при отмене. |
| `ru_pii_guardrail_analysis_cache_requests_total` | `result` | Попадания, промахи, обходы, ошибки и объединённые запросы |
| `ru_pii_guardrail_analysis_cache_latency_seconds_*` | `operation` | Время health, чтения и записи кэша анализа |
| `ru_pii_guardrail_redis_latency_seconds_*` | `operation` | Задержка Redis |
| `ru_pii_guardrail_mapping_size_*` | нет | Размер PII-сопоставления |
| `ru_dictionary_substitution_applied_total` | `rule_id` | Словарные подстановки |
| `ru_dictionary_substitution_mapping_size_*` | нет | Размер словарного сопоставления |
| `ru_synthetic_pii_allowlist_hits_total` | `rule_id`, `entity_type` | Разрешённые синтетические PII |
| `ru_regulated_topic_policy_blocked_total` | `category`, `rule_id` | Блокировки AML/CFT / ПОД/ФТ |
| `ru_pre_egress_policy_blocked_total` | `category` | Блокировки исходных конфигураций и журналов |
| `ru_final_payload_leak_check_blocked_total` | `rule_id` | Блокировки финальной проверки |

Метрики появляются после первого подходящего запроса. Они не содержат исходный
текст, значения, смещения или служебные метки.

LiteLLM создаёт отдельные экземпляры защитного обработчика для стадий до и после
вызова провайдера, но все они используют одни процессные метрики. После запроса с
маскированием должны появиться как минимум `ru_pii_guardrail_pre_calls_total`,
`ru_pii_guardrail_post_calls_total` и
`ru_pii_guardrail_analyzer_latency_seconds_count`. Их отсутствие при наличии
трафика означает неисправность регистрации метрик; проверьте журналы запуска на
`Prometheus metric registration conflict`.

`ru_pii_guardrail_post_calls_total{result="provider_failure_cleanup"}` означает,
что внешний вызов завершился ошибкой или отменён при отключении клиента,
а защитный слой удалил временное
`pii_mapping:*` немедленно, не дожидаясь его срока жизни. Рост ошибок удаления
отражается в `ru_pii_guardrail_fail_open_total{operation="mapping_delete"}`.

`ru_pii_guardrail_fail_closed_total{operation="preprocessing_timeout"}` и
код `pii_preprocessing_timeout` означают исчерпание общего бюджета проверки,
не неисправность NER. Безусловные повторы такого ввода не рекомендуются.
Отмена одного ожидающего общего анализа не прерывает соседей; после отмены
последнего ожидающего исходящее соединение анализа закрывается. В Compose наш
ASGI-адаптер обнаруживает обрыв и во время предварительного анализа.
`pii_guardrail_client_disconnected` и `outcome="cancelled"` означают остановку
нашей обработки и очистку; событие содержит только идентификатор запроса.
Бюджет времени остаётся независимым ограничением для живого клиента.

При `stream=false` обнаруженное отключение клиента регистрируется LiteLLM как
`499`. Сам по себе этот статус не означает отказ модели. Отмена включена
штатной `general_settings.cancel_on_disconnect`; сетевой посредник может
задержать обнаружение обрыва. [Проверка и ограничения](research/nonstream-disconnect.md).

На маршрутах `openai/...` наш SSE-адаптер проверяет завершение до обработки SDK.
`ru_upstream_streams_total{api="chat"|"responses",outcome="incomplete"}` означает
EOF без завершающего события, повреждённую или слишком большую запись;
`complete` — настоящее завершение, `provider_incomplete` — штатный
`response.incomplete`, `provider_error` — ошибка провайдера или транспорта,
`cancelled` — закрытие ещё не завершённой попытки. Это счётчик попыток, не
число клиентских запросов; ранний HTTP-отказ до открытия SSE сюда не входит.
Причину протокольного отказа смотрите в `upstream_stream_result`: например,
`missing_terminal`, `truncated_record`, `done_without_terminal`, `event_too_large`.
Если заголовки уже переданы клиенту, HTTP 200 сам по себе не доказывает успех.

Ошибка закрытия HTTP отмечается `upstream_stream_close_failed` и счётчиком
`ru_upstream_stream_cleanup_errors_total`; ошибка закрытия итератора —
`pii_guardrail_stream_close_failed`, удаления записи — `pii_guardrail_cleanup_failed`.
После штатной остановки процесса ожидается `upstream_http_pool_closed`.
На других протоколах `pii_guardrail_stream_incomplete` отражает лишь
незавершённость, видимую обработчику восстановления, а не независимую проверку
исходного SSE. [Сетевые проверки и границы защиты](research/stream-disconnect.md).

Для растущей истории сравнивайте `result="hit"` и `result="miss"` у
`ru_pii_guardrail_analysis_cache_requests_total`. `bypass` означает отсутствие
пригодного хеша виртуального ключа или соли, `coalesced` — объединение
одновременных одинаковых промахов, `error` — отказ чтения или записи с переходом
к обычному анализу. Метрики не содержат HMAC, текст или пользовательские метки.

### Presidio Analyzer

| Метрика | Метки | Назначение |
| --- | --- | --- |
| `ru_presidio_analyzer_requests_total` | `outcome` | Итог запросов Analyzer |
| `ru_presidio_analyzer_latency_seconds_*` | `outcome` | Полная задержка внутри Analyzer |
| `ru_presidio_analyzer_entities_detected_total` | `entity_type` | Найденные сущности |
| `ru_presidio_analyzer_capacity_rejections_total` | `reason` | Переполнение очереди и таймаут |
| `ru_presidio_analyzer_capacity_active` | нет | Число активных анализов в процессе |
| `ru_presidio_analyzer_capacity_waiting` | нет | Число запросов в локальной очереди процесса |
| `ru_presidio_analyzer_failures_total` | `reason` | Ограниченные причины ошибок |
| `ru_presidio_analyzer_ner_failures_total` | `phase`, `failure_class` | Отказы обязательной NER |
| `ru_presidio_analyzer_ner_inference_total` | `outcome` | Итог попыток NER |
| `ru_presidio_analyzer_ner_inference_duration_seconds_*` | `outcome` | Время NER без очереди |
| `ru_presidio_analyzer_ner_input_tokens_*` | `outcome` | Фактическое число входных токенов NER |
| `ru_presidio_analyzer_ner_windows_processed_*` | `outcome` | Полностью обработанные окна |
| `ru_presidio_analyzer_queue_wait_seconds_*` | `outcome` | Ожидание локальной очереди Analyzer |
| `ru_presidio_analyzer_phase_duration_seconds_*` | `phase`, `outcome` | Время Presidio, NER и объединения результатов |
| `ru_presidio_analyzer_input_characters_*` | нет | Размер отдельного текстового поля в символах |
| `ru_presidio_analyzer_text_chunks_*` | нет | Число наружных фрагментов одного поля |
| `ru_presidio_analyzer_text_chunk_characters_*` | нет | Размер обработанного наружного фрагмента |
| `ru_presidio_analyzer_merge_decisions_total` | `reason`, `winner_source`, `loser_source` | Разрешение пересечений детекторов |
| `ru_presidio_analyzer_runtime_info` | `profile`, `precision`, `backend` | CPU, FP32 и движок Triton |
| `ru_presidio_ner_ready` | нет | Последнее известное состояние NER, без сетевого запроса при сборе |
| `ru_presidio_triton_local_inflight` | нет | Активные HTTP-вычисления, известные этому процессу Analyzer |
| `ru_presidio_triton_unconfirmed_completions` | нет | Накопленное число вызовов с неизвестным завершением в Triton; не текущая удалённая параллельность |

`ru_pii_guardrail_analyzer_latency_seconds_*` измеряет весь HTTP-вызов из
LiteLLM, а `ru_presidio_analyzer_latency_seconds_*` — обработку в Analyzer вместе
с ожиданием его локальной очереди. Метки имеют ограниченный набор значений и не
содержат исходные данные.

Метрики `capacity_active` и `capacity_waiting` относятся к одному процессу.
Базовый профиль использует один процесс uvicorn в контейнере. При нескольких
процессах стандартный реестр Prometheus не складывает их значения; для
масштабирования используйте отдельные экземпляры Analyzer и суммируйте серии на
стороне Prometheus. Стандартные значения и измерения:
[профили запуска](deployment.md#стандартные-профили),
[матрица очередей](research/tiny2-queues.md).

При `queue_full` или `queue_timeout` Analyzer и защитный слой возвращают HTTP
503 с заголовком `Retry-After`. Такой запрос остановлен до вызова провайдера.
Клиент может выполнить до трёх повторов, соблюдая указанную задержку, добавляя
случайное отклонение и экспоненциально увеличивая последующие интервалы.

При жёсткой остановке одной реплики LiteLLM выполнявшийся на ней запрос может
получить HTTP 502, хотя остальные реплики продолжают работу. Недоступность Redis
в безопасном режиме даёт HTTP 503 с `Retry-After`; недоступность PostgreSQL
может вернуться платформенным `503 no_db_connection` без этого заголовка.
Отслеживайте коды отдельно от общей доли 5xx и согласуйте повтор POST-запроса с
семантикой клиента, чтобы не дублировать уже начатую операцию у провайдера.

`presidio_ner_boundary_fallback` сообщает число пограничных кластеров, которым
потребовалось резервное правило после повторной проверки. Это событие не
означает отказ или заполненную очередь и не содержит исходного текста и
смещений. Код 503 `window_boundary_unresolved` с `retryable=false` без
`Retry-After` относится к Analyzer версии v0.7.3 и более ранним версиям.
Ошибки загрузки, прогрева и контракта
не позволяют объявить модель готовой. После временного сетевого отказа
Analyzer проверяет тот же комплект и контрольное вычисление; критическую ошибку
контракта автоматически не снимает.
Дополнительные окна входят в `ru_presidio_analyzer_ner_windows_processed_*`.
Рост `ru_presidio_analyzer_text_chunks_*` показывает большие единичные поля, а
не число сообщений клиента. Событие `presidio_analyzer_request` содержит
безопасное поле `text_chunk_count`; текст и координаты в него не входят.

## Управление ёмкостью

Текущие [стандартные профили](deployment.md#стандартные-профили) основаны на
[серверных измерениях #116](research/production-steady-cache-corrected.md) и
[проверке штатной поставки](research/production-defaults.md). Прежняя
[матрица масштабирования](research/scaling-matrix.md) описывает другую модель
и не подтверждает текущую ёмкость для 400 пользователей. Для Analyzer важен
поток нового текста, а не только число запросов.

| Сигнал | Интерпретация | Действие |
| --- | --- | --- |
| Доля `ru_pii_guardrail_analysis_cache_requests_total{result="miss"}` растёт | Увеличивается холодная работа Analyzer | Сопоставить с размером полей и NER-окнами; проверить CPU Analyzer и Triton |
| Очередь и её p95 растут, CPU Triton занят | Не хватает вычислительной ёмкости модели | Проверить время пакетов и ресурсы Triton; увеличение только Analyzer может усилить конкуренцию |
| Растут `ru_presidio_analyzer_capacity_rejections_total` или `ru_pii_guardrail_fail_closed_total{operation="analyzer_overloaded"}` | Очередь уже не принимает нагрузку | Срочно увеличить ёмкость либо снизить частоту запросов; клиентам соблюдать `Retry-After` |
| CPU Analyzer устойчиво близок к лимиту, Triton имеет запас | Насыщаются правила или токенизация | Проверить фазы и масштабировать Analyzer; порог выбирать по своему профилю |
| Растут `ru_presidio_analyzer_ner_windows_processed_*` и `ru_presidio_analyzer_text_chunks_*` | Появились большие новые поля | Проверить задержку и тайм-ауты отдельно от обычного трафика |
| CPU LiteLLM выше 60% или растёт задержка при стабильном Analyzer | Насыщается шлюз | Увеличить обслуживающие экземпляры LiteLLM |
| Растут `codex_lb_active_connections` и задержка OpenAI | Насыщается маршрут ChatGPT OAuth | Масштабировать штатным Helm-механизмом и проверить лимиты подписок |
| Redis вытесняет записи или растёт его задержка | Под угрозой кэш, привязки и таблицы замен | Увеличить память/соединения и проверить отказоустойчивость |
| PostgreSQL использует более 70% соединений | Следующее масштабирование LiteLLM может исчерпать пул | Уменьшить пул процесса, увеличить предел базы или добавить PgBouncer |

Для Kubernetes используйте минимум два сигнала: CPU и прикладной показатель
очереди/отказов. Увеличение должно быть быстрым, уменьшение — с окном
стабилизации не менее десяти минут, чтобы не терять прогретые экземпляры после
короткого спада. Один процесс на Pod делает CPU пригодным для HPA; для
прикладных метрик требуется адаптер `custom.metrics.k8s.io`.

Пределы соединений PostgreSQL, Redis и Analyzer рассчитывайте по максимальному
числу Pod. После изменения `maxReplicas` повторите проверку суммарного числа
соединений и сценарий отказа одного экземпляра.

Текущий NER исполняется в Triton на CPU. Прежние измерения на T4 сохранены
в [историческом отчёте](research/gpu-analyzer-benchmark.md) и не описывают
действующую конфигурацию.

### Разбор всплеска и HTTP 503

[Сопоставьте серверный request_id с аудитом и проверьте причину](troubleshooting.md#разбор-всплеска-и-http-503).
До повтора учитывайте, что ошибка при восстановлении возникает уже после вызова провайдера.
HTTP 200 не гарантирует успешного завершения SSE.

## Политики в мониторинге

- Словарные правила при `DICTIONARY_SUBSTITUTIONS_ENABLED=true` загружаются из
  `dictionary-substitutions.default.json`; контролируйте их по
  `dictionary_substitution_applied` и
  `ru_dictionary_substitution_applied_total`. Исходные фразы и замены не
  записываются.
- При `SYNTHETIC_PII_ALLOWLIST_MODE=allow` правила из
  `SYNTHETIC_PII_ALLOWLIST_JSON` фиксируются событием
  `synthetic_pii_allowlist_applied` и метрикой
  `ru_synthetic_pii_allowlist_hits_total`. В промышленном трафике synthetic/test
  исключения требуют явного согласования; исходные значения не записываются.
- При `REGULATED_TOPIC_POLICY_MODE=block` событие
  `regulated_topic_policy_blocked` и метрика
  `ru_regulated_topic_policy_blocked_total` содержат только категории и правила
  AML/CFT / ПОД/ФТ. Политика не является распознавателем персональных данных и
  не пишет исходный запрос.
- При `PRE_EGRESS_POLICY_MODE=block` событие `pre_egress_policy_blocked`
  означает, что исходная полезная нагрузка остановлена до Analyzer и провайдера.
- При `FINAL_PAYLOAD_LEAK_CHECK_MODE=block` событие
  `final_payload_leak_check_blocked` и метрика
  `ru_final_payload_leak_check_blocked_total` фиксируют итоговую блокировку.
  Значения `FINAL_PAYLOAD_LEAK_CHECK_CANARIES` в телеметрию не попадают.

## Рекомендуемые оповещения

Порог задержки уточните после измерений на целевом оборудовании.

```promql
increase(ru_pii_guardrail_fail_open_total[5m]) > 0
increase(ru_pii_guardrail_fail_closed_total[5m]) > 0
increase(ru_pii_guardrail_fail_closed_total{operation="analyzer_overloaded"}[5m]) > 0
max_over_time(ru_presidio_analyzer_capacity_waiting[5m]) > 0
sum(rate(ru_presidio_analyzer_capacity_rejections_total[5m])) > 0
sum(rate(ru_pii_guardrail_pre_calls_total{result="error"}[5m])) > 0
sum(rate(ru_presidio_analyzer_requests_total{outcome=~"overload|timeout_or_cancelled|analyzer_error"}[5m])) > 0
increase(ru_presidio_analyzer_ner_failures_total[5m]) > 0
sum(rate(ru_presidio_analyzer_ner_inference_total{outcome=~"failure|unavailable"}[5m])) > 0
sum(rate(litellm_proxy_failed_requests_metric_total[5m])) > 0
```

Единый порог задержки Analyzer не задавайте без учёта размера нового ввода:
холодные поля 1k, 8k и 1m имеют принципиально разное время обработки. Для
прогретого внутреннего контура используйте отдельную синтетическую проверку с
целевым p95 не более двух секунд; рабочую задержку сопоставляйте с
`input_characters`, `text_chunks`, `ner_windows_processed` и долей промахов
кэша.

События политик обычно не являются отказом сервиса, но нужны на панели мониторинга:

```promql
sum(rate(ru_pii_guardrail_blocked_total[5m])) > 0
sum(rate(ru_regulated_topic_policy_blocked_total[5m])) > 0
sum(rate(ru_synthetic_pii_allowlist_hits_total[5m])) > 0
sum(rate(ru_pre_egress_policy_blocked_total[5m])) > 0
sum(rate(ru_final_payload_leak_check_blocked_total[5m])) > 0
```

## Структурированные журналы

### Как найти запрос

Скопируйте `X-Ru-Llm-Proxy-Request-Id` из HTTP-ответа, включая ошибку или
начало SSE. LiteLLM создаёт UUID v4 до аутентификации и проверки тела,
заменяет все входные `x-litellm-call-id` и хранит UUID в контексте запроса.
Клиентские `metadata`, `trace_id` и `session_id` не задают этот UUID.
У основного вызова он совпадает с `x-litellm-call-id`. Для сопоставления
со штатной записью SpendLogs используйте **`metadata.litellm_call_id`**:
у успешного ответа первичный ключ `request_id` строки может быть ID ответа
провайдера. До вызова модели записи может не быть.

```bash
docker compose logs --no-log-prefix --no-color litellm nginx presidio-analyzer |
  jq -c --arg id '95465418-b654-4fc7-a829-6df41b13af90' 'select(.request_id == $id)'
```

Сначала проверьте `gateway_request_completed`: `http.response.status_code`
показывает отправленный HTTP-статус, `gateway.stream` — началась ли выдача SSE,
`gateway.outcome` — итог обработки. HTTP 200 совместим с `incomplete`,
`upstream_failure`, `stream_error`, `post_call_failure`, `client_disconnected` и `cancelled`.
`response.incomplete` означает `incomplete` независимо от PII; отсутствие
терминального события — `stream_error`. Ошибка модели — `upstream_failure`,
а получение терминального события само по себе не означает успех.
При обрыве до отправки заголовков статуса может не быть.
Для HTTP 401/403 до первой попытки вызова модели итог — `auth_error`,
после попытки — `upstream_failure`. Явно отмеченный отказ защиты или
обрыв потока имеет приоритет над этой классификацией. Успешный повтор
после HTTP-ошибки отражается как `success` с несколькими попытками.
`gateway.deployment_attempts` считает вызовы хука развёртывания LiteLLM,
включая повторы; внутренние повторы SDK он не видит. На DEBUG каждой такой
попытке соответствует `gateway_deployment_attempt` с `gateway.attempt`.
Событие `gateway_guardrail_audit` описывает отдельное решение защиты:
для нескольких guardrails решений может быть несколько. Различайте
`guardrail.mode=pre_call` и отказ при восстановлении `post_call`.

Входной Nginx берёт UUID из ответа LiteLLM. При отсутствии ответа, например
при локальном 413, используется собственный 32-значный `$request_id`.
На внутренних маршрутах `analyzer_access` и `triton_access` принимается
только канонический UUID v4 в нижнем регистре. Индекс поля — от 1 до
1 000 000 без ведущих нулей. При неверном индексе ID сохраняется, а индекс
не используется. В A+B порядок `nginx.upstream`, `nginx.upstream_status` и
`nginx.time` соответствует порядку попыток; `"502, 200"` — успешное переключение.
У Analyzer различайте поля по `analyzer.text_field_index`, в Nginx — по `nginx.field`.
Для Triton UUID передаётся также как `id` HTTP V2 infer. Для внутреннего
маршрута codex-lb — как `x-request-id`; отправка отмечена `codex_lb_request`.
Это работает также для точного доверенного адреса `CODEX_LB_BASE_URL`.
Nginx C проверяет UUID, передаёт его в пул и пишет `dmz_api_access`;
панель пишет `dmz_admin_access` с собственным ID. Вместо сырого error log
доступны HTTP-статус и фиксированный `error.type` (например, `access_denied`
или `upstream_unavailable`).
Нативные записи этих процессов могут не содержать ID. Для поиска отдельного
инференса используйте `triton_access`, а не строку запуска модели.

### Настройки и переход на схему 1.0

Для действующей установки используйте [инструкцию обновления и отката](upgrades/structured-logging.md),
включая комплект автономного развёртывания C и mapping существующих индексов.

| Переменная | По умолчанию | Действие |
| --- | --- | --- |
| `LOG_FORMAT` | `json` | Один объект NDJSON на строку; `text` — локальное чтение без JSON-парсера |
| `LOG_LEVEL` | `INFO` | Порог `DEBUG`, `INFO`, `WARNING`, `ERROR` или `CRITICAL` |
| `LOG_MAX_EVENT_BYTES` | `8192` | Предел UTF-8 без разделителя строки для Python, включая адаптеры; диапазон 512–1048576 |
| `AUDIT_LOG_ENABLED` | `true` | `gateway_guardrail_audit` независимо от порога; `false` выключает только этот аудит процесса |

После изменения пересоздайте затронутые контейнеры, на A+B — на обоих узлах.
При сокращении удаляются необязательные детали, остаются базовые поля,
`request_id` и `truncated: true`. Очередь Python ограничена 512 событиями
на обработчик; при заполнении или отказе записи возможна потеря событий.
Уровень аудита не гарантирует доставку при сбое. Ротация, хранение и лимиты
суммарного объёма — ответственность инфраструктуры.

LiteLLM и Analyzer публикуют метрики процесса через Prometheus.
`ru_llm_logging_dropped_total` разделяет `queue_full` (очередь заполнена),
`serialization` (сбой формирования записи) и `write` (ошибка вывода).
Для оповещения о потерях используйте условие:

```promql
sum by (service, reason) (increase(ru_llm_logging_dropped_total[5m])) > 0
```

Заполнение очереди: `ru_llm_logging_queue_size / ru_llm_logging_queue_capacity`.
При нескольких workers и callback `prometheus` LiteLLM настраивает
`PROMETHEUS_MULTIPROC_DIR` до запуска дочерних процессов. `/metrics/`
показывает сумму потерь за время жизни экземпляра и сумму размеров и ёмкостей
очередей активных workers (`livesum`). Два workers дают ёмкость 1024 события.
Фоновая публикация выполняется раз в 250 мс; после аварии последние изменения
могут потеряться. При замене worker LiteLLM очищает метрики размера и ёмкости
завершившегося процесса. Без multiprocess, в том числе у штатного Analyzer,
scrape показывает один процесс. Счётчик не учитывает потери после записи в stdout.

Штатный `--log_config` и обработчики Uvicorn используют единый форматтер.
Произвольные сообщения библиотек заменяются классификацией источника и уровня,
прямой вывод дочерних программ, включая Prisma, изолирован. У Triton и codex-lb
адаптер запуска учитывает также миграции: `vendor_log` не содержит исходной
строки или стека. У Nginx фиксированный access-формат без URI, IP клиента и
User-Agent; `LOG_MAX_EVENT_BYTES` к нему не применяется. Вместо сырого
текста сетевых ошибок используйте статусы попыток. Для проверки конфигурации
есть `application_start_failed`. Redis и PostgreSQL имеют собственные журналы.

При обновлении переключите читателей и индекс одновременно: старое строковое
`event` несовместимо с объектом. Двойной записи нет. Ниже точки обозначают
вложенные поля. Обязательные поля: `@timestamp` (UTC RFC 3339, `date`),
`schema_version`, `service.name`, `log.level`, `event.action` (`keyword`)
и `message` (`text`). ID запроса — `keyword`, `truncated` — `boolean`.

| Раньше | Теперь | Тип / смысл |
| --- | --- | --- |
| `event` | `event.action` | `keyword`, название события |
| `latency_ms`, `duration_ms` | `event.duration` | `long`, наносекунды; для мс делите на 1 000 000 |
| `status`, `guardrail_mode`, `block_reason` аудита | `guardrail.status`, `guardrail.mode`, `guardrail.reason` | `keyword` |
| `error_type`, `error_code` | `error.type`, `error.code` | `keyword`, без текста исключения |
| `redaction_count`, `entity_counts` | `guardrail.redaction_count`, `guardrail.entity_counts` | целое, объект счётчиков |
| `outcome`, `capacity`, `text_field_index` Analyzer | `analyzer.outcome`, `analyzer.capacity`, `analyzer.text_field_index` | строка, объект, целое |
| `phase`, `failure_class`, `startup_step`, `startup_cause` | `analyzer.phase`, `analyzer.failure_class`, `analyzer.startup_step`, `analyzer.startup_cause` | `keyword`; step/cause ограничены перечислением |
| `method`, `status` Nginx | `http.request.method`, `http.response.status_code` | `keyword`, `integer` |
| `upstream_status`, `field` | `nginx.upstream_status`, `nginx.field` | строки |
| Произвольные `model`, имена политик и ID словарей | Не экспортируются | Не подставляйте пользовательские строки в индекс |

### Vector, Elasticsearch и Kibana

Сборщик можно заменить без изменения приложений. Эталон для Vector 0.49.0:
[источник и доставка](../monitoring/vector-kubernetes.yaml) +
[преобразование](../monitoring/vector-transform.yaml). Укажите адрес
`ELASTICSEARCH_URL` и отберите только Pod приложений с меткой
`app.kubernetes.io/part-of=ru-llm-proxy`. Проверьте имена исключённых контейнеров.
`kubernetes_logs` снимает оболочку CRI и объединяет частичные строки до разбора
`parse_json(.message)`. В `kubernetes` попадают только `namespace`, `pod`,
`container`, `node`. Остаточные фрагменты, текст и неизвестная схема заменяются
`invalid_container_event` без исходного содержимого. Для схемы 1.0 Vector
заново собирает документ из разрешённых полей, формирует `message` по
`event.action`, проверяет типы и имена счётчиков. Неизвестное действие также
даёт `invalid_container_event`. При добавлении события внесите его в
`ru_llm_logging/contract.py` и список `actions` в преобразовании. Определите
допустимые поля в `events.py` и Vector, добавьте mapping для поисковых полей
и проверьте результат через `tests/logging/vector.py`. Штатные события не требуют
регулярных выражений. `LOG_FORMAT=text` не предназначен для этой цепочки.

```bash
export ELASTICSEARCH_URL=http://127.0.0.1:9200
vector validate --no-environment monitoring/vector-*.yaml
curl -fsS -X PUT "$ELASTICSEARCH_URL/_index_template/ru-llm" \
  -H 'Content-Type: application/json' --data-binary @monitoring/index-template.json
vector -c monitoring/vector-kubernetes.yaml -c monitoring/vector-transform.yaml
```

Установите [шаблон](../monitoring/index-template.json) до первой записи
в `ru-llm-v1-*`. `dynamic: false` оставляет дополнительные поля в `_source`
без автоматического расширения mapping. Создайте в Kibana представление
`ru-llm-v1-*` с полем времени `@timestamp`. Примеры KQL для Discover:

```text
request_id: "95465418-b654-4fc7-a829-6df41b13af90"
service.name: "presidio-analyzer" AND log.level: "ERROR"
event.action: "gateway_guardrail_audit" AND guardrail.status: "blocked"
http.response.status_code: 503
http.response.status_code: 200 AND gateway.stream: true AND NOT gateway.outcome: "success"
truncated: true
event.action: "invalid_container_event"
```

Локально `make test-logging` запускает pytest с pytest-asyncio и prometheus-client и измеряет CPU
и байты трёх событий на синтетический запрос, без сети и записи в Docker.
`make test-logging-e2e` проверяет LiteLLM и Nginx с тестовым провайдером.
`make test-logging-vector` подаёт в Vector корректные и повреждённые записи
после CRI. `make test-logging-elk` дополнительно запускает Elasticsearch и
Kibana 8.17.3 на случайных loopback-портах, проверяет готовность Kibana,
устанавливает шаблон, индексирует результат Vector через REST, ищет по UUID
и удаляет окружение. Для двух последних целей нужен `vector` в PATH или
`VECTOR=/путь/к/vector`. Для контейнерных проверок нужен Docker Compose.

### События защиты

Перед анализом шлюз пишет `gateway_guardrail_request_shape`. Событие содержит
только форму запроса: `call_type`, вид нагрузки, признак потоковой передачи,
количество сообщений, элементов `input`, определений инструментов и текстовых
полей, суммарный и максимальный размер текста в символах. Признаки
`previous_response_id`, `prompt_cache_key` и количество элементов с непрозрачным
`encrypted_content` записываются без их значений. По `request_id` это событие
сопоставляется с итоговым `gateway_guardrail_audit` и позволяет отделить время
защитной обработки от проблем следующего компонента.

Для встроенных текстовых вложений `gateway_attachment_request_shape` содержит
`request_id`, `attachment_count` и `attachment_bytes`. Ошибки разбора,
лимитов и обязательных зависимостей видны в `gateway_guardrail_audit` по
коду `attachment_*`. Для блокировок содержимого действуют коды соответствующих
политик. Имена файлов и их содержимое в события не включаются.

Основной итоговый контракт решения на уровне шлюза — `gateway_guardrail_audit`.
Он содержит `request_id`, `event.duration`, `guardrail.status`, `guardrail.mode`,
а также поля `call_type`, `policy_mode`, `policy_result`, `redaction_count`,
`entity_counts` внутри `guardrail`. При отказе проверяйте `guardrail.reason`,
`error.code` и разрешённые правила.

В поставляемом образе LiteLLM откройте **Logs → запрос → Evaluation Details**
и раскройте нужную pre-call или post-call карточку `ru-llm-proxy`. При
`store_prompts_in_spend_logs: true` раздел **Raw Guardrail Response** показывает
безопасную сводку: например, `pre_egress_policy_blocked`, правило
`env_secret_assignment` и число его срабатываний; при сбое — код и операцию,
например `fail_closed` / `mapping_load`. При `store_prompts_in_spend_logs: false`
LiteLLM заменяет это поле на `REDACTED_BY_LITELM` и в PostgreSQL, и в штатном UI.
Поля `guardrail_action`, `guardrail_status`, `violation_categories`,
`masked_entity_count` и `ru_guardrail_report` сохраняются и доступны через Logs
API и Export Log, но произвольную сводку `ru_guardrail_report` штатный viewer не
отображает.

Идентификаторы встроенных правил включаются только из фиксированного списка.
Настраиваемые ID словарных и регулируемых правил в новые записи не входят: для
словарной политики сохраняются действие и общее число применённых подстановок.
Прежние строки в PostgreSQL автоматически не переписываются и должны защищаться
доступом к БД и Logs API.

**Masked Entities** штатная карточка показывает только для фактических замен.
Счётчики сущностей, обнаруженных перед блокировкой, и состояние анализа остаются
в `ru_guardrail_report` для Logs API и Export Log. Post-call карточка
восстановления не повторяет pre-call счётчики.

Эти данные передаются в стандартной записи LiteLLM: `guardrail_action`,
`guardrail_status`, `violation_categories`, `masked_entity_count` и
версионированная сводка `ru_guardrail_report`. Маскирование и словарные замены
получают статус `guardrail_flagged`, поэтому Guardrails Monitor показывает их
как `flagged`, а не `blocked`; статус `guardrail_intervened` зарезервирован для
блокирующих решений. Сводка содержит состояние анализа, счётчики обнаруженных
типов сущностей, разрешённые коды правил и
диагностику (`error_code`, `failure_operation`, `error_type`) из фиксированных
значений. Известные метки SSE приводятся к публичным типам ошибок proxy, а
неизвестные сохраняются как `upstream_error`, без исходной метки и текста
исключения. В словарной карточке вместо ID сохраняется
`dictionary_substitution_count`, включая подстановки с `restore: false`.
Классификация в `ru_pii_guardrail_pre_calls` и `gateway_guardrail_audit`
сохраняет прежнюю семантику. При `store_prompts_in_spend_logs: false`
LiteLLM редактирует `messages`, `response` и `guardrail_response` в
spend-логе; при `true` эти поля могут сохранять исходные данные и доступ к
ним необходимо ограничить отдельно. Сводка guardrail не публикует исходные
значения при обоих вариантах настройки.

#### Доступ к Monitor и Logs

[Кому доступны карточки, глобальные счётчики и текст ошибок](admin-access.md#доступ-к-monitor-и-logs).
Очистка карточки не означает очистку ошибок провайдера и журнала процесса.

### Запись карточек

Proxy игнорирует переданный клиентом массив
`metadata.standard_logging_guardrail_information`: карточки формируются только
по фактическим серверным решениям. Повторная доставка одного события
дедуплицируется по имени guardrail и режиму. Все карточки включаются в первую
штатную spend-запись после завершения цепочки guardrail; отдельный `UPDATE`
для дозаписи карточек не используется. Если соответствующие success- или
error-логи отключены настройками LiteLLM, обходной записи не выполняется.

Dashboard LiteLLM не модифицируется. Для сквозной проверки используйте
`make test-guardrail-ui` (Docker, Node 20+, доступный Node-модуль `playwright`
и Chromium, либо `CHROME_CHANNEL=chrome`). Тест создаёт отдельный PostgreSQL и
проверяет БД, Logs API, штатные карточки и JSON-экспорт в обоих режимах
`store_prompts_in_spend_logs`. Отдельный сценарий отклоняет настоящий `INSERT`
в PostgreSQL и проверяет MASK, BLOCK и очистку Redis во время сбоя, а также
обычную запись и штатные повторные попытки LiteLLM после его снятия.

Каждое обращение к Analyzer получает тот же серверный `request_id` и порядковый
`text_field_index`. Analyzer проверяет формат этих заголовков и не принимает в
журнал произвольные значения клиента. `presidio_analyzer_request` содержит
также `outcome`, полную задержку, ожидание очереди, размер поля, агрегаты
сущностей и состояние ограничителя нагрузки. `presidio_analyzer_phase`
разделяет время Presidio (spaCy и зарегистрированные правила), NER и
объединения результатов.
`presidio_ner_inference` добавляет фактическое число токенов и NER-окон.
Жизненный цикл модели отражают `presidio_ner_startup_begin`,
`presidio_ner_startup_ready` и `presidio_ner_startup_failed`.

| Событие | Уровень | Назначение |
| --- | --- | --- |
| `gateway_guardrail_request_shape` | `INFO` | Безопасные размеры и форма запроса до обращения к Analyzer |
| `gateway_attachment_request_shape` | `INFO` | Число и суммарный декодированный размер принятых текстовых вложений |
| `gateway_guardrail_audit` | `INFO` | Одно безопасное решение до вызова модели |
| `pii_analysis_cache` | `INFO`/`WARNING` | Попадание, промах, обход, объединение или ошибка кэша без текста и HMAC |
| `pii_guardrail_masked`, `pii_guardrail_blocked` | `INFO` | Маскирование или блокировка PII |
| `dictionary_substitution_applied` | `INFO` | Словарная замена |
| `synthetic_pii_allowlist_applied` | `INFO` | Исключение синтетического значения |
| `regulated_topic_policy_blocked` | `INFO` | Блокировка регулируемой темы |
| `pre_egress_policy_blocked` | `INFO` | Блокировка конфигурации или журнала |
| `final_payload_leak_check_blocked` | `INFO` | Блокировка итоговой нагрузки |
| `pii_guardrail_restored`, `pii_guardrail_stream_restored` | `INFO` | Восстановление ответа |
| `pii_guardrail_stream_incomplete` | `INFO` | EOF без завершающего события; незавершённый буфер отброшен |
| `pii_guardrail_stream_close_failed` | `WARNING` | Ошибка или тайм-аут закрытия исходящего потока; удаление сопоставления всё равно выполняется |
| `upstream_stream_result` | `INFO` | API, итог попытки и ограниченная причина протокольного отказа, без содержимого SSE |
| `upstream_stream_close_failed`, `upstream_http_pool_close_failed` | `WARNING` | Ошибка или тайм-аут закрытия HTTP-ресурса |
| `upstream_http_pool_closed` | `INFO` | Общие HTTP-пулы процесса закрыты |
| `pii_guardrail_unsupported_response` | `WARNING` | Неизвестный непотоковый формат ответа; сопоставление удаляется без восстановления |
| `pii_guardrail_cleanup_failed` | `WARNING` | Redis не удалил сопоставление; запись ограничена настроенным TTL |
| `pii_guardrail_failure_cleanup` | `INFO` | Удаление сопоставления после ошибки или обнаруженного отключения клиента |
| `pii_guardrail_failure_cleanup_failed` | `WARNING` | Неудачная очистка после ошибки; исходная ошибка сохраняется, запись ограничена TTL |
| `pii_guardrail_failed_open`, `pii_guardrail_failed_closed` | `ERROR` | Ошибка зависимости |
| `pii_guardrail_analyzer_overloaded` | `ERROR` | Перегрузка Analyzer |
| `presidio_analyzer_request`, `presidio_analyzer_phase`, `presidio_ner_inference` | `INFO` | Обработка и этапы Analyzer |
| `presidio_ner_boundary_fallback` | `INFO` | Число пограничных кластеров, потребовавших резервной обработки; без текста и смещений |
| `presidio_ner_startup_failed` | `CRITICAL` | Модель не готова |

Во всех событиях запрещены исходный запрос, найденные значения, смещения,
API-ключи, токены и непрозрачное состояние Responses API из
`reasoning/compaction.encrypted_content`. `request_id` не используйте как метку
Prometheus.

Аудит клиентских запросов и аудит административных действий ведутся отдельно.
Для действий администраторов собирайте доступные LiteLLM audit logs, журналы
SSO/обратного прокси для `/ui` и Admin API, штатные журналы административных
действий `codex-lb`, а также историю GitOps. Границы и роли описаны в
[admin-access.md](admin-access.md).

## Guardrails Monitor и проверка обработчиков

`guardrail_info` возвращается через `GET /guardrails/list`; интерфейс LiteLLM
может не показывать его произвольные поля. Для фактического мониторинга
используйте метрики и журналы.

Параметр `entities` в ответе содержит полный контракт типов, которые умеет
обрабатывать Analyzer. Это описание возможностей, а не статистика конкретных
запросов.

```bash
make guardrails-list STACK=litellm-presidio
make guardrails-smoke STACK=litellm-presidio
```

`guardrails-smoke` предназначен для локального Docker Compose. Он проверяет
обычный и потоковый запрос, `x-litellm-applied-guardrails`, SSE до `[DONE]` и
отсутствие принадлежащих проверке Redis-сопоставлений после ответа. Очистка
проверяется через `docker compose exec -T redis`; таймауты задают
`CURL_CONNECT_TIMEOUT` и `CURL_MAX_TIME`.

При `PROTOCOL_SMOKE_ENABLED=true` сценарий получает тип маршрута из `/model/info`
с административным ключом. Неизвестный или смешанный маршрут считается ошибкой.
Для GLM-моста проверяются документированные отказы и успешные альтернативы:
единственный обязательный инструмент и полная видимая история. Для нативного
Responses сохраняются выбор инструмента по имени и `previous_response_id`.
Проверки восстановления и очистки Redis обязательны в обоих случаях.

В инструментальном тесте GLM значение явно объявляется непрозрачным: модель
должна передать его без проверки формата. Обычный текст вместо вызова остаётся
ошибкой, даже если в нём восстановлен email. Такая инструкция проверяет
обратимость замены, но не устраняет возможные отказы модели принимать
плейсхолдеры в произвольных пользовательских задачах.

### Доступ к Logs и Guardrails Monitor

[Матрица прав на просмотр и экспорт](admin-access.md#доступ-к-monitor-и-logs).

## Клиенты зависимостей

Защитный обработчик переиспользует Redis- и HTTPX-клиенты в пределах процесса и
цикла событий. Рост задержки может означать как медленную зависимость, так и
насыщение пула. Настройки `PII_GUARDRAIL_REDIS_MAX_CONNECTIONS`,
`PII_GUARDRAIL_ANALYZER_MAX_CONNECTIONS` и остальные лимиты перечислены в
[configuration.md](configuration.md). `close_guardrail_dependency_clients()`
закрывает пулы во встраиваемом запуске.

## Исходящие соединения

Собирайте решения CNI, шлюза исходящего трафика или firewall для:

- новых внешних FQDN из `litellm`;
- обращений `codex-lb` к разрешённым конечным точкам OpenAI и неожиданных
  направлений из этого контейнера;
- попыток интернет-доступа из Analyzer, Redis или PostgreSQL;
- изменения DNS-направлений после обновления LiteLLM или провайдера.

Сетевые журналы должны содержать только сервис, адрес назначения, порт и решение
политики. Регламент: [docs/egress-controls.md](egress-controls.md); шаблоны:
[`deploy/kubernetes/egress`](../deploy/kubernetes/egress).

## Обновление LiteLLM

[Обновить выпуск](upgrades/README.md) · [Миграция PostgreSQL и проверка зависимости](upgrades/litellm.md).

## Ссылки

- [Prometheus в LiteLLM](https://docs.litellm.ai/docs/proxy/prometheus)
- [Маршрутизация LiteLLM](https://docs.litellm.ai/docs/proxy/load_balancing)
- [Защитные обработчики LiteLLM](https://docs.litellm.ai/docs/proxy/guardrails/custom_guardrail)
- [Журналирование LiteLLM](https://docs.litellm.ai/docs/proxy/logging)
- [Наблюдаемость codex-lb](https://soju06.github.io/codex-lb/deployment/kubernetes/#observability)
