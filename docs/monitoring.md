# Мониторинг и эксплуатация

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

Сначала сохраните время, `request_id`, модель, API, режим потока, код ошибки,
`reason`/`failure_class` и `Retry-After`, если они есть. Не прикладывайте токены,
текст запроса, содержимое Redis или OAuth-файлы. Общего сообщения
`pii guardrail unavailable` недостаточно для установления причины.

Для отказов guardrail возьмите серверный UUID из HTTP-заголовка
`X-Ru-Llm-Proxy-Request-Id` и найдите `event=gateway_guardrail_audit` с тем же
`request_id` и `status=blocked` в журналах LiteLLM. При сбое восстановления
может быть и более ранняя запись `status=allowed` с тем же ID: исходящий запрос
уже прошёл проверку, а ошибка возникла при обработке ответа. В обращении к
администратору достаточно указать UUID, время и HTTP-статус.

Заголовок возвращается для `pii_blocked`, `pre_egress_policy_blocked`,
`final_payload_leak_check_blocked`, `regulated_topic_policy_blocked`,
`guardrail_dependency_unavailable`, `analyzer_overloaded`, `analyzer_unavailable`
и `pii_preprocessing_timeout` в Chat Completions, Responses и Messages. Он не
добавляется на успешные ответы, ошибки провайдера и другие отказы (например,
`pii_history_storage_unavailable`). Если SSE уже начался с HTTP 200, последующий
сбой не может изменить отправленные заголовки.

При временных `503` от guardrail (`analyzer_overloaded`, повторяемый
`analyzer_unavailable` и `guardrail_dependency_unavailable`) Chat Completions,
Responses и Messages возвращают `Retry-After`. Например, значение `2` означает,
что клиенту рекомендуется подождать две секунды перед повтором. Сам заголовок
не запускает повтор и не гарантирует, что следующая попытка будет успешной.
При сбое чтения Redis на этапе восстановления модель уже могла обработать
запрос: повтор POST может вызвать её снова. Для `pii_preprocessing_timeout` и
неповторяемых отказов Analyzer guardrail не добавляет `Retry-After`.

| Признак | Что произошло | Действие |
| --- | --- | --- |
| `analyzer_overloaded`, `queue_full` | Все места ожидания этого процесса заняты | Снизить всплеск или повторить с задержкой; проверить размер новых полей и распределение по репликам |
| `analyzer_overloaded`, `queue_timeout` | Место выполнения не освободилось вовремя | Сопоставить ожидание с длительностью анализа; одна длинная очередь не добавляет CPU |
| `window_boundary_unresolved` | Analyzer v0.7.3 или старше не подтвердил границу сущности | Проверить версии Analyzer; на старой версии сохранить счётчики события без текста запроса и не повторять вслепую |
| В Analyzer `required_ner_unavailable`, у клиента `analyzer_unavailable` | Отказ обязательной NER; подробность в `failure_class` | Проверить каждый Triton и внутренний маршрут Nginx через `make health` |
| `triton_unavailable` / `triton_overloaded` | Сетевой отказ или отказ очереди Triton | Проверить готовность, очередь, ресурсы модели; соблюдать `Retry-After` |
| `triton_contract_invalid` | Не совпал доверенный комплект или формат тензоров | Исправить поставку и перезапустить; слепые повторы бесполезны |
| `analysis_deadline_exceeded` / `pii_preprocessing_timeout` | Истёк бюджет документа или всей предварительной обработки | Проверить размер нового текста и конкуренцию; не повторять безусловно тот же большой ввод |
| NER `ready`, но есть отказы очереди | Модель исправна, не хватает доступных мест | Готовность не является обещанием свободной вычислительной ёмкости |

Один элемент очереди Analyzer — одно поле, не весь пользовательский диалог.
По умолчанию на процесс есть 2 активных места и 32 ожидающих; ожидание до 30 с
в functional и 45 с в production.
До этого возможна задержка пула HTTPX LiteLLM, после — ожидание пакета в Triton.
Ограничения относятся к разным уровням: 30/45 с не являются полным временем ответа.
В production Nginx допускает до двух попыток анализа при отдельных ошибках;
он не повторяет уже отправленный POST в Triton. Задержки попыток могут складываться.

Сравните по репликам `capacity_active`, `capacity_waiting`,
`queue_wait_seconds`, время фаз и число NER-окон. Дополните их штатными метриками
Triton с внутреннего `8002/metrics` и загрузкой CPU/памяти контейнеров.
Очередь 32/45 с проверена в production на [длительной нагрузке и всплесках](research/production-steady-cache-corrected.md),
не на любом размере контекста или числе потребителей.
После обнаруженного обрыва отменённое ожидание удаляется из очереди, активная
работа останавливается кооперативно. Но посредник может задержать сигнал, а
принятое вычисление Triton — завершиться. Измерения и отдельные открытые
наблюдения сохранены в [#110](https://github.com/vovkins/ru-llm-proxy/issues/110)
и [#116](https://github.com/vovkins/ru-llm-proxy/issues/116).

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
Он содержит `request_id`, `model`, `status`, `latency_ms`, `guardrail_mode`,
`call_type`, `policy_mode`, `policy_result`, `redaction_count`, `entity_counts`,
а при ошибке — `block_reason`, `error_code` и ограниченные правила/категории.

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

В LiteLLM 1.111.0 роли `proxy_admin` и `proxy_admin_viewer` видят глобальный
обзор Guardrails Monitor и детализацию. Администратор организации
(`org_admin`) тоже может получить глобальный обзор со счётчиками всего
прокси, а не только своей организации; детализация Monitor для него
недоступна. Это не предоставляет доступа к чужим строкам Logs, карточкам
или экспорту: их проверка прав остаётся отдельной. Такое поведение принято
для установки с одной организацией. Если на одном прокси появятся
организации, которым нельзя видеть активность друг друга, пересмотрите
доступ к Monitor до их подключения.

Гарантия очистки относится **только к карточке guardrail и её JSON-экспорту**.
Подробности штатных ошибок сохраняются для диагностики: даже при
`store_prompts_in_spend_logs: false` текст ошибки провайдера может остаться
в `metadata.error_information` в PostgreSQL и отображаться в Logs. Журнал
процесса LiteLLM также не очищается этой настройкой. Предоставляйте доступ
к Logs, PostgreSQL и журналам процесса только тем, кому разрешено читать
такую диагностику. Не включайте хранение запросов и ответов ради просмотра
карточек: оно может сохранить исходные данные в штатных полях Logs.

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

Результат проверки штатных обработчиков LiteLLM `1.111.0` на двух синтетических
организациях:

| Роль | Logs, детали и экспорт | Monitor: обзор / детализация |
| --- | --- | --- |
| Владелец записи | Свои записи | Запрещён / запрещена |
| Участник с разрешением `/spend/logs` в команде | Записи разрешённой команды через UI и Logs API v2 | Запрещён / запрещена |
| Пользователь другой команды или организации | Свои записи, без доступа к контрольной записи чужой команды | Запрещён / запрещена |
| Администратор организации без членства в команде | Статус администратора организации сам по себе не даёт доступа к карточкам команд | Глобальные агрегаты при запросе в контексте своей организации / запрещена |
| Администратор proxy и read-only администратор | Все проверенные записи | Глобальные агрегаты / доступна |
| Ключ только для инференса или запрос без авторизации | Запрещены | Запрещён / запрещена |

Устаревший `/spend/logs` для обычных пользователей в проверке возвращал только
собственные записи; командный доступ проверен через `/spend/logs/v2` и UI.
Read-only администратор не смог изменить настройки команды.

В проверенной конфигурации **обзор Monitor не изолирует агрегаты**:
администратор организации получил те же счётчики, что и администратор proxy,
включая данные второй организации. Чужие карточки и их экспорт были
недоступны. Вариант для отдельного согласования — ограничить
`/guardrails/usage/*` на административном входе глобальными ролями proxy,
с проверкой роли на доверенном шлюзе.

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

Администратору: [обновление по версии](upgrades/README.md), включая
[миграцию PostgreSQL LiteLLM](deployment.md#миграция-postgresql-litellm).
Ниже приведён список для разработчика, меняющего версию зависимости.

Основа LiteLLM закреплена по версии `1.111.0` и SHA-256 в
`litellm/Dockerfile`; тестовые зависимости и образы используют ту же версию.
Перед обновлением измените тег и digest в Dockerfile и тестовых Compose-файлах,
а также версию `litellm` в `tests/requirements-guardrails.txt`. Проверьте
`make test-guardrail` и `make test-flow` с пересобранным тестовым образом.

Для применения обновления достаточно пересобрать производный образ LiteLLM и
пересоздать его контейнер; весь проект пересобирать не нужно:

```bash
make update-litellm STACK=litellm-presidio
```

Без изменения закреплённой основы эта команда не устанавливает новый выпуск.
Перед обновлением сохраните PostgreSQL, где находятся пользователи, ключи,
бюджеты и статистика.

Минимальный проверочный список обновления:

1. Записать текущий тег и digest из `litellm/Dockerfile` для отката.
2. Сделать резервную копию PostgreSQL.
3. Выполнить `make update-litellm STACK=litellm-presidio`.
4. Проверить `make health STACK=litellm-presidio`.
5. Проверить `make guardrails-list STACK=litellm-presidio`.
6. Проверить `make guardrails-smoke STACK=litellm-presidio` в локальном окружении Docker Compose.
7. Проверить `make test-final-leak-proxy`.
8. Проверить `make routing-smoke STACK=litellm-presidio`.
9. Выполнить `make monitor-smoke STACK=litellm-presidio` и запрос с PII.
10. При регрессии оставьте вход закрытым. [Проверьте совместимость схемы БД](upgrades/README.md#до-и-после-работ)
    перед возвратом версии: один старый образ не отменяет миграции.

Изменения `presidio/Dockerfile` или зависимостей Analyzer требуют `make build`;
изменения `.env` или `litellm-config.yaml` — пересоздания соответствующего
сервиса.

`codex-lb` закреплён отдельно и не обновляется командой `make update-litellm`.
Его обновление, резервное копирование и откат описаны в
[codex-lb.md](codex-lb.md#обновление).

## Ссылки

- [Prometheus в LiteLLM](https://docs.litellm.ai/docs/proxy/prometheus)
- [Маршрутизация LiteLLM](https://docs.litellm.ai/docs/proxy/load_balancing)
- [Защитные обработчики LiteLLM](https://docs.litellm.ai/docs/proxy/guardrails/custom_guardrail)
- [Журналирование LiteLLM](https://docs.litellm.ai/docs/proxy/logging)
- [Наблюдаемость codex-lb](https://soju06.github.io/codex-lb/deployment/kubernetes/#observability)
