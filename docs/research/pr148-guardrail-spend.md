# PR #148: итоги записи карточек guardrail в spend-журнал

[Повторное ревью PR #148](https://github.com/vovkins/ru-llm-proxy/pull/148#issuecomment-7225339230) выявило две проблемы на `374bf71` (LiteLLM `1.98.0`): 24 успешных Responses SSE вызвали 144 попытки `UPDATE` (24 изменили строку), а после единичного PostgreSQL `40001` одна строка осталась без `post_call`.

## Итог приёмки

| Критерий ревью | Результат |
|---|---|
| Одна полная строка с первого `INSERT`; клиент не ждёт БД | На коде `8bb8ca2` сквозные проверки подтвердили, что карточки попадают в штатную очередь до записи, а Chat, ранний отказ и Responses SSE завершаются при заблокированном `INSERT`. Сохраняются исходный `request_id`, статус, usage и стоимость. |
| Полная запись после временного `40001` | На `8bb8ca2` целевой Responses SSE завершился без ожидания БД; первая попытка `INSERT` получила `40001`, вторая сохранила одну строку с тремя карточками и одним начислением. Отдельно проверены пакетный повтор, исчерпание попыток и восстановление после остановки PostgreSQL. |
| Нет SQL-опроса и дозаписи карточек | Дозапись удалена. В нагрузочном сравнении три профиля исходного PR дали **3 389** карточных `UPDATE`, из них **2 961** не затронул строку. На `2b6c19a` и на снимке с повторами `f330997` — **0** в каждом профиле. Это не означает ноль штатных SQL-операций LiteLLM для индексов и агрегатов guardrail. Нагрузку на `8bb8ca2` не повторяли. |
| Срок хранения и очистка просроченных строк под нагрузкой | **Не закрыто.** Отчёт подтверждает исправление записи, а не выполнение всех условий слияния PR. |

## Реализация и сквозные проверки

### Первый `INSERT` и независимость клиента

- `72fd48b` добавил свидетель первого `INSERT`: [тестовый PostgreSQL-триггер](../../tests/e2e/guardrail_spend_snapshot.sql) сохраняет снимок, а [E2E-проверка](../../tests/e2e/check_guardrail_spend.py) сопоставляет его с итоговой строкой и карточками Logs API по `litellm_call_id`. Проверяются `request_id`, статус, usage, стоимость и наличие `startTime`/`endTime`.
- На исходном `374bf71` (вызов `5ce58014-3c95-4e8e-817b-f3cfe05a1fb5`, `STORE_PROMPTS_IN_SPEND_LOGS=false`) прокси передал строку в очередь до второго `post_call`. В первом `INSERT` был только `test-mask/pre_call`; обе `post_call`-карточки появились позже в той же строке.
- `a84bfe3` обновил [базовый образ](../../litellm/Dockerfile) до LiteLLM `1.111.0` с закреплённым digest. Вместо локального патча используется штатное отложенное логирование: [прокси включает его при активных `post_call`](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/common_request_processing.py#L3981-L3987), [SSE-итератор сохраняет вызов логирования на терминальном событии](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/responses/streaming_iterator.py#L669-L688), [прокси исполняет его после цепочки guardrail](https://github.com/BerriAI/litellm/blob/v1.111.0/litellm/proxy/utils.py#L5337-L5351).
- `46bc0d2` удалил SQL-опрос и обходной `UPDATE`. [`guardrail_reporting.py`](../../litellm_guardrails/guardrail_reporting.py) синхронизирует серверные карточки с метаданными logging-объекта и ранним `standard_logging_object`, удаляя подмены и дубликаты. `request_id`, usage, стоимость и запись остаются у штатного LiteLLM.
- [Тестовый probe](../../tests/e2e/guardrail_spend_probe.py) удерживает финальную `post_call`-карточку: до снятия барьера требуется ноль передач в очередь, после — одна с полным набором карточек. Второй барьер удерживает реальный `insert_with_deliveries`: клиент получает весь ответ, целевой строки и снимка в БД ещё нет, но прямой `SELECT 1` и Logs API доступны. Probe, барьеры и триггеры не используются в рабочем образе и нагрузочном контуре.

Диагностика отключения клиента, обосновавшая переход на `1.111.0`:

| Вариант | Chat SSE | Responses SSE |
|---|---|---|
| Стоковая `1.98.0` без дозаписи | 3/3 строки в повторной проверке | 0/3 |
| `1.98.0` + прежний Responses-патч | Строки отсутствуют | Строки отсутствуют |
| Стоковая `1.111.0` | 8/8 строк с `pre_call` и `cancelled` | 8/8 строк с `pre_call` и `cancelled` |

### Ограниченный повтор PostgreSQL `40001`

[Тестовый `BEFORE INSERT`](../../tests/e2e/guardrail_spend_serialization_fault.sql) возвращает `40001` только для выбранного `litellm_call_id`; число сбоев отсчитывает sequence, которая переживает rollback. На стоковой `1.111.0` ошибка пришла как Prisma `P2010` (`RawQueryError`); writer не распознал её как временную и не повторил проблемную часть пакета на уровне репозитория.

[`spend_writer.py`](../../litellm_guardrails/spend_writer.py) добавляет до трёх повторов через **50/100/200 мс** только для `40001`. Повторяется неизменившаяся незаписанная часть пакета, с теми же `request_id`, `startTime` и ID начисления. Уже записанные части и вызов провайдера не повторяются. Смешанный legacy/ledger пакет делится на независимые части: исчерпание повторов одной не лишает вторую её попытки записи.

При длительном сбое незаписанные карточные строки отбрасываются, но начисления по возможности сохраняются отдельно (`accounting-only`). И полные, и сокращённые записи подчиняются одному байтовому лимиту, включая одиночную слишком большую запись. В исходном writer при лимите 10 000 байт добавление `accounting-only` записей поднимало очередь до 34 982 байт. Исчерпание и окончательные потери видны раздельно в `ru_spend_log_serialization_retries_total`, `ru_spend_log_serialization_exhausted_total`, `ru_spend_log_queue_bytes`, `ru_spend_log_rows_dropped_total{reason=...}` и `ru_spend_log_charges_dropped_total{reason=...}`. Unit-покрытие: [`test_spend_writer.py`](../../litellm_guardrails/tests/test_spend_writer.py).

| Сценарий | Что проверено |
|---|---|
| `serialization-responses-sse` | Один `response.completed` со статусом `completed` и восстановленным текстом при заблокированной записи. Одна передача в очередь, затем `40001 → успех` с неизменными ID, usage, стоимостью и тремя карточками (`pre_call` и два `post_call`). Первый успешный `INSERT` полон, в БД ровно одна строка, карточки совпадают с Logs API. Провайдер вызван один раз, счётчик повторов вырос на единицу. После отдельного flush — одна применённая запись начисления, прирост `key/info.spend` равен стоимости строки. |
| Единичный `40001` в пакете Chat | `A ✓ → B 40001 → B ✓ → C ✓` (1/2/1 строки). Все четыре строки полны; суммарное начисление соответствует четырём строкам и четырём вызовам провайдера. |
| Длительный `40001` | `A ✓ → B 40001 ×4 → accounting-rescue(B) ✓ → C ✓`. Утрачены только две карточные строки `B`; начисления сохранены с исходными delivery ID, нового цикла повторов нет. |
| Остановка PostgreSQL | `P1017` обрабатывается штатным путём временных ошибок; очередь остаётся в тестовом лимите 40 000 байт. После запуска БД последний буферизованный и новый Responses-запросы записывает тот же процесс, без перезапуска прокси. |

Отрицательный контроль Responses SSE: локальный повтор отключили только во временном probe. Строка в итоге появилась, но тест отклонил исход — после реального `40001` счётчик повторов на уровне репозитория не вырос.

### Прогоны

[`make test-guardrail-ui`](../../tests/e2e/test_guardrail_ui.sh) покрывает обычные и потоковые Chat/Responses, ранние `pii_blocked` и `pre_egress_policy_blocked` без вызова провайдера, подмену карточек, словарь, несколько guardrail, ошибки upstream/Redis и очистку Redis при отключении клиента. Проверяются оба значения `STORE_PROMPTS_IN_SPEND_LOGS`, UI, `disable_spend_logs`, `disable_error_logs` и сбои writer. Как в [CI](../../.github/workflows/baseline.yml), использованы Playwright `1.59.1` и `CHROME_CHANNEL=chrome`.

| Ревизия прокси | Свидетельство |
|---|---|
| `46bc0d2` | 2 247 unit-тестов и полный UI/E2E после удаления дозаписи. |
| Этап ограниченного повтора (`cf97808`) | 2 255 unit-тестов и полный UI/E2E с проверками сбоев. Рабочий код совпадает с нагрузочным снимком `f330997`; различаются только артефакты документации. |
| `8bb8ca2` | 2 261 unit-тест и 177 целевых unit-тестов. С новой тестовой обвязкой `serialization-responses-sse` прошёл при `false` (`e36bea46-1466-4439-96a0-82b76e878319`) и `true` (`dc07d7f6-8693-4e3d-a2bb-29fd73aadb28`), а также в общем блоке сериализации (`d803bae6-f7a1-4ed1-a185-a4889df03c16`). |
| `8bb8ca2` + новая тестовая обвязка, полная матрица | В журнале `PASS` для обоих UI-прогонов, 16 отключений Chat SSE и 16 Responses SSE, обоих отключённых журналов, всех сценариев `40001` (Responses SSE: `85899dfa-f69c-43aa-bce7-07b6e400a1e2`) и восстановления PostgreSQL. Ошибок тестов или `make` в журнале нет; внешняя обёртка zsh завершилась ошибкой после тестов, не сохранив exit code `make`. |

## Нагрузочное сравнение

### Методика

[`guardrail_spend_compare.py`](../../tests/load/guardrail_spend_compare.py) запускает каждую ревизию в отдельном worktree и одноразовом Compose-проекте с пустыми PostgreSQL и Redis. Общие ресурсы: PostgreSQL 16 — 1 CPU / 1 GiB; LiteLLM — 2 CPU / 2 GiB; mock-провайдер и Analyzer — 1 CPU / 512 MiB. В запросе 1000 синтетических единиц и уникальный email; отчёт не содержит запросов, ответов или ключей. `store_prompts_in_spend_logs=false`; E2E-триггеры и probe не устанавливаются. Mock выдаёт уникальные Chat ID.

| Профиль | Нагрузка на ревизию |
|---|---|
| `steady` | 240 запросов за 60 с: по 60 обычных и потоковых Chat и Responses. |
| `responses-burst` | 128 Responses SSE, запланированных одновременно. |
| `early-refusals` | 240 обычных Chat за 30 с, ожидаются `422` с подтверждённой причиной `pii_blocked` и ноль вызовов провайдера. |

Запросы стартуют по независимому расписанию после общего барьера (допустимое опоздание — 500 мс). Успех требует HTTP 200 и восстановленного значения; SSE дополнительно требует корректный терминальный кадр, для Responses — `status=completed`. В успешных профилях ожидается один вызов провайдера и одна spend-строка на запрос.

После прогрева перед каждым профилем сбрасывается `pg_stat_statements`. Общий SQL — сумма `calls` целевой БД, включая фоновую работу и выгрузку очередей; запросы наблюдателя исключены. Карточный `UPDATE` — `UPDATE "LiteLLM_SpendLogs"` с `guardrail_information`, включая `calls − rows` без изменённых строк. Записанные строки — сумма вставок, обновлений и удалений по `pg_stat_database`; отдельно считается прирост spend-строк. WAL измеряется по разнице LSN, CPU PostgreSQL — по cgroup только за клиентский интервал; SSE-задержка — до конца потока.

После появления последней строки ожидаются минимум 16 с (интервал writer’а 10 с, jitter до 5 с), две секунды без карточных `UPDATE` и отсутствие активных spend-writer’ов. Затем прокси штатно останавливается с выгрузкой очередей; финальные SQL/WAL снимаются после остановки прокси при работающем PostgreSQL. Logs API в нагрузочном тесте не используется: полнота карточек проверена в отдельной E2E-матрице.

### Результаты

Сравнение трёх версий **28.11.2026, 16:42:13–16:55:39 UTC**: **1 824/1 824 ожидаемых исходов** в девяти профилях, без нарушения расписания; максимальное опоздание **24,782 мс**. Отдельный прогон снимка с повторами **22:02:32–22:06:48 UTC**: **608/608 ожидаемых исходов**, максимальное опоздание **23,913 мс**. Во всех профилях ровно одна spend-строка на запрос и штатное завершение прокси; нет ошибок ответов, deadlock или принудительных остановок.

В колонках задержек — p95/p99 в мс, WAL — MiB, CPU — среднее число занятых ядер. `UPDATE (0 строк)` показывает общее число карточных попыток и число без затронутой строки. `—` означает, что в профиле нет SSE.

| Профиль | Версия | Запросы | RPS | Клиент | SSE | SQL / запрос | Строк БД / запрос | Spend-строк | `UPDATE` (0 строк) | WAL | CPU БД |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| steady | main `23d7f77` | 240 | 3,993 | 111,416 / 122,838 | 112,051 / 115,196 | 0,383333 | 3,679167 | 240 | 0 (0) | 1,114 | 0,010285 |
| steady | PR `374bf71` | 240 | 3,992 | 113,875 / 220,787 | 113,875 / 117,903 | 2,862500 | 6,529167 | 240 | 570 (510) | 1,783 | 0,015603 |
| steady | fix `2b6c19a` | 240 | 3,992 | 130,731 / 150,596 | 126,629 / 150,596 | 0,858333 | 9,041667 | 240 | 0 (0) | 3,583 | 0,013518 |
| steady | fix + retry `f330997` | 240 | 3,991 | 132,534 / 156,306 | 135,313 / 138,386 | 0,750000 | 8,708333 | 240 | 0 (0) | 3,500 | 0,016737 |
| responses-burst | main `23d7f77` | 128 | 56,260 | 2260,770 / 2268,255 | = клиент | 0,125000 | 3,023438 | 128 | 0 (0) | 0,559 | 0,017118 |
| responses-burst | PR `374bf71` | 128 | 52,118 | 2432,055 / 2442,376 | = клиент | 5,453125 | 9,031250 | 128 | 681 (553) | 1,173 | 0,030881 |
| responses-burst | fix `2b6c19a` | 128 | 39,733 | 3164,445 / 3200,815 | = клиент | 0,484375 | 8,093750 | 128 | 0 (0) | 2,205 | 0,012955 |
| responses-burst | fix + retry `f330997` | 128 | 47,072 | 2683,282 / 2696,487 | = клиент | 0,414062 | 8,078125 | 128 | 0 (0) | 2,216 | 0,016064 |
| early-refusals | main `23d7f77` | 240 | 7,982 | 78,663 / 106,888 | — | 2,112500 | 1,025000 | 240 | 0 (0) | 0,574 | 0,015538 |
| early-refusals | PR `374bf71` | 240 | 7,983 | 71,154 / 83,785 | — | 11,108333 | 7,750000 | 240 | 2138 (1898) | 1,504 | 0,028689 |
| early-refusals | fix `2b6c19a` | 240 | 7,978 | 80,152 / 99,174 | — | 2,470833 | 6,125000 | 240 | 0 (0) | 1,881 | 0,014905 |
| early-refusals | fix + retry `f330997` | 240 | 7,976 | 88,119 / 126,192 | — | 2,370833 | 6,779167 | 240 | 0 (0) | 2,052 | 0,016474 |

- У `main` нет карточных `UPDATE`, потому что `main` ещё не записывал карточки. У исправления карточки уже в штатной вставке; в данных видны штатные операции с `LiteLLM_SpendLogGuardrailIndex` и `LiteLLM_DailyGuardrailMetrics`.
- Относительно исходного PR общий SQL/запрос у `2b6c19a` снизился на **70,01% / 91,12% / 77,76%** (steady / burst / отказы). При этом WAL вырос на **100,90% / 88,04% / 25,06%**, клиентский p95 — на **14,80% / 30,11% / 12,65%**. Средний CPU БД в burst и при отказах снизился.
- На снимке `f330997` с повторами SQL/запрос не вырос относительно `2b6c19a` ни в одном профиле. Поведение при `40001` проверялось в E2E, а не в нагрузочном замере.
- Один прогон на профиль на локальном Docker Desktop — не оценка production capacity или статистически значимого изменения задержки. Между исходным PR и исправлением одновременно обновился LiteLLM (`1.98.0 → 1.111.0`), изменились фоновые агрегаты и схема учёта. Разницу в WAL и задержках нельзя приписать только удалению `UPDATE`.
- После первого прогона пересчитаны только производные классификаторы карточных `UPDATE` и штатных `INSERT`: PostgreSQL нормализовал литералы, а образы различались квалификацией `"public"`. Исходные SQL, WAL, нагрузка и задержки не менялись. Хеши исходных данных и обеих версий драйвера сохранены в приложении; тесты harness — **85 passed**.

### Воспроизведение

```bash
# Полная функциональная матрица (Playwright 1.59.1 доступен Node.js).
CHROME_CHANNEL=chrome make test-guardrail-ui

# Исходное трёхстороннее сравнение на одинаковой нагрузке.
python3 tests/load/guardrail_spend_compare.py \
  --allow-load \
  --output-dir /absolute/path/to/pr148-spend-load \
  --revision main=23d7f77859ee7843078958e76478c967b8729b40 \
  --revision before=374bf719986574ba3abd952654c249a59e8bbe70 \
  --revision fixed=2b6c19a498eeb33b8627e371e75f67dd4f3bafcb

# Точный снимок версии с повторами, если объект есть в локальном Git.
python3 tests/load/guardrail_spend_compare.py \
  --allow-load \
  --output-dir /absolute/path/to/pr148-stage3-load \
  --revision fixed=f330997438624750d1626141ffd153f12c5fcb6f
```

Если объекта `f330997` нет, можно использовать `fixed=cf97808a1435e77b1852e28d7685a9b388b5f7b6`: он отличается только артефактами документации, не кодом или стендом. Драйвер пишет `comparison.json`, `comparison.md`, безопасные клиентские выборки и нормализованный `pg_stat_statements` без значений параметров. Для сокращённого прогона доступны `--steady-requests`, `--burst-requests`, `--refusal-requests`.

## Что остаётся до слияния

- Согласовать с владельцами аудита и биллинга срок хранения: **30 дней в ревью — предложение, а не решение**. Проверить фактические настройки развёртывания и оба профиля ([обычный](../../litellm-config.yaml) и [Codex LB](../../litellm-config.codex-lb.yaml)); в репозитории срок не задан.
- Проверить штатную очистку `LiteLLM_SpendLogs` по `startTime`: индекс на реальной схеме, координацию между репликами и удаление старых строк вместе с карточками при параллельной нагрузке без удаления свежих. Замерить скорость удаления, хвост, размер таблицы с индексами и TOAST, запас под WAL и работу autovacuum. Описать первый запуск и мониторинг; либо явно согласовать вынос критерия с автором ревью.
- Если для слияния требуется нагрузочное подтверждение именно текущего SHA, повторить замеры на нём: E2E на `8bb8ca2` и нагрузка на `f330997` — разные свидетельства.

## Исходные данные JSON

Ниже два исходных отчёта без изменений: сравнение трёх ревизий и отдельный прогон снимка с повторами. Данные можно извлечь в самостоятельные JSON-файлы:

```bash
python3 - <<'PY'
import re
from pathlib import Path

report = Path("docs/research/pr148-guardrail-spend.md").read_bytes()
comparison, retry = re.findall(rb"^```json\n(.*?)^```$", report, re.M | re.S)
Path("pr148-comparison.json").write_bytes(comparison)
Path("pr148-retry.json").write_bytes(retry)
PY
```

<details>
<summary>Сравнение трёх ревизий: main / PR / fix</summary>

```json
{
  "schema_version": 1,
  "started_at": "2026-11-28T16:42:13.287695+00:00",
  "parameters": {
    "units_per_request": 1000,
    "steady_requests": 240,
    "steady_scheduled_seconds": 60.0,
    "responses_burst_requests": 128,
    "responses_burst_scheduled_seconds": 0.0,
    "early_refusal_requests": 240,
    "early_refusal_scheduled_seconds": 30.0,
    "postgres": "16-alpine, 1 CPU, 1 GiB, pg_stat_statements.track=all",
    "litellm_container": "2 CPU, 2 GiB",
    "mock_provider_analyzer": "1 CPU, 512 MiB, response delay 20 ms",
    "load_generator": "prestarted Python threads, ready barrier before epoch, one worker per request",
    "max_allowed_start_delay_ms": 500.0,
    "proxy_batch_write_seconds": 10,
    "proxy_batch_write_max_jitter_seconds": 5,
    "scheduler_fence_seconds": 16,
    "card_update_quiet_seconds": 2.0,
    "measurement": "after warmup; bounded scheduler DML fence; graceful LiteLLM shutdown flush before final SQL/WAL",
    "observer_exclusion": "observer statements use postgres DB; exact spend count SELECT is excluded",
    "raw_content_retained": false
  },
  "harness": {
    "compose_sha256": "b6e8c30e7f872ba1d6db3c58df8a4cf4916c038111051bf091c3ce94400ddd9f",
    "config_sha256": "650b7e77dc065a0f9392979277aab3b7f89d2c08cdcf1d352203fb203eda4f3f",
    "mock_provider_sha256": "48e34d328ece6848bca0fa5df9072e782a3950ee3f0baf188a1c08fe7106e795",
    "driver_sha256": "f6ad39d1ea202a82c01612722a4e1a253b19990286a56357a0870db34382e440"
  },
  "docker": {
    "ncpu": 4,
    "memory_bytes": 8320233472,
    "architecture": "aarch64",
    "operating_system": "Docker Desktop"
  },
  "runs": [
    {
      "label": "main",
      "requested_revision": "23d7f77859ee7843078958e76478c967b8729b40",
      "sha": "23d7f77859ee7843078958e76478c967b8729b40",
      "image": "ru-pr148-spend-load:main-23d7f77859ee",
      "image_id": "sha256:852b918882c6e731164240d34a3dbfa3fbb43a7d1c30e0eaec5bb8bb00788eaf",
      "profiles": [
        {
          "profile": "steady",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "200": 240
            },
            "outcome_counts": {
              "restored": 120,
              "success": 120
            },
            "operation_counts": {
              "chat:nonstream": 60,
              "chat:stream": 60,
              "responses:nonstream": 60,
              "responses:stream": 60
            },
            "scheduled_duration_seconds": 60.0,
            "elapsed_seconds": 60.098114,
            "completed_requests_per_second": 3.99347,
            "client_latency_ms": {
              "p50": 91.47,
              "p95": 111.416,
              "p99": 122.838
            },
            "nonstream_latency_ms": {
              "p50": 88.585,
              "p95": 105.562,
              "p99": 123.136
            },
            "sse_completion_ms": {
              "p50": 93.798,
              "p95": 112.051,
              "p99": 115.196
            },
            "max_scheduled_start_delay_ms": 13.717,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 4,
          "provider_requests_after": 244,
          "provider_requests_delta": 240,
          "drain_seconds": 25.584563,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 60.188802,
          "measurement_seconds": 91.464256,
          "spend_rows_before": 5,
          "spend_rows_after": 245,
          "spend_rows_inserted": 240,
          "database_rows_written": 883,
          "database_rows_written_per_request": 3.679167,
          "postgres_tup_inserted": 782,
          "postgres_tup_updated": 90,
          "postgres_tup_deleted": 11,
          "postgres_xact_commit": 243,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 1161941,
          "wal_bytes_per_request": 4841.420833,
          "wal_lsn_bytes": 1168552,
          "wal_records": 3215,
          "wal_fpi": 4,
          "postgres_docker_stats": {
            "sample_count": 31,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 1.633,
            "p95_cpu_percent": 2.5,
            "peak_cpu_percent": 2.88
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.010284919747903031,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 92,
            "sql_calls_per_request": 0.383333,
            "native_spend_insert_calls": 11,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 39,
            "observer_reset_calls_excluded": 1,
            "statement_count": 25
          }
        },
        {
          "profile": "responses-burst",
          "workload": {
            "request_count": 128,
            "expected_outcome_count": 128,
            "failure_count": 0,
            "http_status_counts": {
              "200": 128
            },
            "outcome_counts": {
              "restored": 128
            },
            "operation_counts": {
              "responses:stream": 128
            },
            "scheduled_duration_seconds": 0.0,
            "elapsed_seconds": 2.275144,
            "completed_requests_per_second": 56.260175,
            "client_latency_ms": {
              "p50": 2203.206,
              "p95": 2260.77,
              "p99": 2268.255
            },
            "nonstream_latency_ms": null,
            "sse_completion_ms": {
              "p50": 2203.206,
              "p95": 2260.77,
              "p99": 2268.255
            },
            "max_scheduled_start_delay_ms": 20.703,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 244,
          "provider_requests_after": 372,
          "provider_requests_delta": 128,
          "drain_seconds": 16.359603,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 2.343947,
          "measurement_seconds": 25.309051,
          "spend_rows_before": 245,
          "spend_rows_after": 373,
          "spend_rows_inserted": 128,
          "database_rows_written": 387,
          "database_rows_written_per_request": 3.023438,
          "postgres_tup_inserted": 384,
          "postgres_tup_updated": 3,
          "postgres_tup_deleted": 0,
          "postgres_xact_commit": 106,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 583901,
          "wal_bytes_per_request": 4561.726562,
          "wal_lsn_bytes": 585864,
          "wal_records": 1433,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 2,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 1.005,
            "p95_cpu_percent": 1.82,
            "peak_cpu_percent": 1.82
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.017118132978291775,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 16,
            "sql_calls_per_request": 0.125,
            "native_spend_insert_calls": 1,
            "native_spend_insert_rows": 128,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 26,
            "observer_reset_calls_excluded": 1,
            "statement_count": 10
          }
        },
        {
          "profile": "early-refusals",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "422": 240
            },
            "outcome_counts": {
              "expected_refusal": 240
            },
            "operation_counts": {
              "chat:nonstream": 240
            },
            "scheduled_duration_seconds": 30.0,
            "elapsed_seconds": 30.068466,
            "completed_requests_per_second": 7.981784,
            "client_latency_ms": {
              "p50": 63.993,
              "p95": 78.663,
              "p99": 106.888
            },
            "nonstream_latency_ms": {
              "p50": 63.993,
              "p95": 78.663,
              "p99": 106.888
            },
            "sse_completion_ms": null,
            "max_scheduled_start_delay_ms": 5.163,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 372,
          "provider_requests_after": 372,
          "provider_requests_delta": 0,
          "drain_seconds": 17.325405,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 30.147243,
          "measurement_seconds": 52.643056,
          "spend_rows_before": 373,
          "spend_rows_after": 613,
          "spend_rows_inserted": 240,
          "database_rows_written": 246,
          "database_rows_written_per_request": 1.025,
          "postgres_tup_inserted": 240,
          "postgres_tup_updated": 6,
          "postgres_tup_deleted": 0,
          "postgres_xact_commit": 624,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 600050,
          "wal_bytes_per_request": 2500.208333,
          "wal_lsn_bytes": 602248,
          "wal_records": 1715,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 16,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 0.815,
            "p95_cpu_percent": 2.68,
            "peak_cpu_percent": 2.68
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.01553780549874966,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 507,
            "sql_calls_per_request": 2.1125,
            "native_spend_insert_calls": 5,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 28,
            "observer_reset_calls_excluded": 1,
            "statement_count": 16
          }
        }
      ]
    },
    {
      "label": "before",
      "requested_revision": "374bf719986574ba3abd952654c249a59e8bbe70",
      "sha": "374bf719986574ba3abd952654c249a59e8bbe70",
      "image": "ru-pr148-spend-load:before-374bf7199865",
      "image_id": "sha256:47adde221d6a725a49b03e18f1fc645600535667ca411b599b23fd5bf35f1fd8",
      "profiles": [
        {
          "profile": "steady",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "200": 240
            },
            "outcome_counts": {
              "restored": 120,
              "success": 120
            },
            "operation_counts": {
              "chat:nonstream": 60,
              "chat:stream": 60,
              "responses:nonstream": 60,
              "responses:stream": 60
            },
            "scheduled_duration_seconds": 60.0,
            "elapsed_seconds": 60.116661,
            "completed_requests_per_second": 3.992238,
            "client_latency_ms": {
              "p50": 93.895,
              "p95": 113.875,
              "p99": 220.787
            },
            "nonstream_latency_ms": {
              "p50": 90.438,
              "p95": 113.614,
              "p99": 220.787
            },
            "sse_completion_ms": {
              "p50": 96.976,
              "p95": 113.875,
              "p99": 117.903
            },
            "max_scheduled_start_delay_ms": 5.26,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 4,
          "provider_requests_after": 244,
          "provider_requests_delta": 240,
          "drain_seconds": 16.277731,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 60.223199,
          "measurement_seconds": 81.648037,
          "spend_rows_before": 5,
          "spend_rows_after": 245,
          "spend_rows_inserted": 240,
          "database_rows_written": 1567,
          "database_rows_written_per_request": 6.529167,
          "postgres_tup_inserted": 1319,
          "postgres_tup_updated": 128,
          "postgres_tup_deleted": 120,
          "postgres_xact_commit": 821,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 1859434,
          "wal_bytes_per_request": 7747.641667,
          "wal_lsn_bytes": 1869944,
          "wal_records": 5992,
          "wal_fpi": 4,
          "postgres_docker_stats": {
            "sample_count": 31,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 0.616,
            "p95_cpu_percent": 2.13,
            "peak_cpu_percent": 2.55
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.015603023635365657,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 687,
            "sql_calls_per_request": 2.8625,
            "native_spend_insert_calls": 10,
            "native_spend_insert_rows": 240,
            "card_update_calls": 570,
            "card_update_calls_per_request": 2.375,
            "card_update_rows": 60,
            "card_update_zero_row_attempts": 510,
            "observer_spend_count_calls_excluded": 26,
            "observer_reset_calls_excluded": 1,
            "statement_count": 34
          }
        },
        {
          "profile": "responses-burst",
          "workload": {
            "request_count": 128,
            "expected_outcome_count": 128,
            "failure_count": 0,
            "http_status_counts": {
              "200": 128
            },
            "outcome_counts": {
              "restored": 128
            },
            "operation_counts": {
              "responses:stream": 128
            },
            "scheduled_duration_seconds": 0.0,
            "elapsed_seconds": 2.455949,
            "completed_requests_per_second": 52.118346,
            "client_latency_ms": {
              "p50": 2323.233,
              "p95": 2432.055,
              "p99": 2442.376
            },
            "nonstream_latency_ms": null,
            "sse_completion_ms": {
              "p50": 2323.233,
              "p95": 2432.055,
              "p99": 2442.376
            },
            "max_scheduled_start_delay_ms": 24.782,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 244,
          "provider_requests_after": 372,
          "provider_requests_delta": 128,
          "drain_seconds": 16.279757,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 2.521585,
          "measurement_seconds": 22.798578,
          "spend_rows_before": 245,
          "spend_rows_after": 373,
          "spend_rows_inserted": 128,
          "database_rows_written": 1156,
          "database_rows_written_per_request": 9.03125,
          "postgres_tup_inserted": 768,
          "postgres_tup_updated": 132,
          "postgres_tup_deleted": 256,
          "postgres_xact_commit": 802,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 1222311,
          "wal_bytes_per_request": 9549.304688,
          "wal_lsn_bytes": 1229808,
          "wal_records": 3522,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 2,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 3.17,
            "p95_cpu_percent": 6.17,
            "peak_cpu_percent": 6.17
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.030881365657276512,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 698,
            "sql_calls_per_request": 5.453125,
            "native_spend_insert_calls": 1,
            "native_spend_insert_rows": 128,
            "card_update_calls": 681,
            "card_update_calls_per_request": 5.320312,
            "card_update_rows": 128,
            "card_update_zero_row_attempts": 553,
            "observer_spend_count_calls_excluded": 26,
            "observer_reset_calls_excluded": 1,
            "statement_count": 12
          }
        },
        {
          "profile": "early-refusals",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "422": 240
            },
            "outcome_counts": {
              "expected_refusal": 240
            },
            "operation_counts": {
              "chat:nonstream": 240
            },
            "scheduled_duration_seconds": 30.0,
            "elapsed_seconds": 30.062508,
            "completed_requests_per_second": 7.983366,
            "client_latency_ms": {
              "p50": 63.326,
              "p95": 71.154,
              "p99": 83.785
            },
            "nonstream_latency_ms": {
              "p50": 63.326,
              "p95": 71.154,
              "p99": 83.785
            },
            "sse_completion_ms": null,
            "max_scheduled_start_delay_ms": 5.387,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 372,
          "provider_requests_after": 372,
          "provider_requests_delta": 0,
          "drain_seconds": 18.462505,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 30.139229,
          "measurement_seconds": 53.701497,
          "spend_rows_before": 373,
          "spend_rows_after": 613,
          "spend_rows_inserted": 240,
          "database_rows_written": 1860,
          "database_rows_written_per_request": 7.75,
          "postgres_tup_inserted": 1192,
          "postgres_tup_updated": 291,
          "postgres_tup_deleted": 377,
          "postgres_xact_commit": 2812,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 1562945,
          "wal_bytes_per_request": 6512.270833,
          "wal_lsn_bytes": 1576840,
          "wal_records": 6313,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 16,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 3.396,
            "p95_cpu_percent": 5.5,
            "peak_cpu_percent": 5.5
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.028688856451633233,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 2666,
            "sql_calls_per_request": 11.108333,
            "native_spend_insert_calls": 6,
            "native_spend_insert_rows": 240,
            "card_update_calls": 2138,
            "card_update_calls_per_request": 8.908333,
            "card_update_rows": 240,
            "card_update_zero_row_attempts": 1898,
            "observer_spend_count_calls_excluded": 29,
            "observer_reset_calls_excluded": 1,
            "statement_count": 25
          }
        }
      ]
    },
    {
      "label": "fixed",
      "requested_revision": "2b6c19a498eeb33b8627e371e75f67dd4f3bafcb",
      "sha": "2b6c19a498eeb33b8627e371e75f67dd4f3bafcb",
      "image": "ru-pr148-spend-load:fixed-2b6c19a498ee",
      "image_id": "sha256:b8770c840e2e81f9da9ba5a672fdc2c8c45b87bf656bc8de7bafe5e378bd7fdc",
      "profiles": [
        {
          "profile": "steady",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "200": 240
            },
            "outcome_counts": {
              "restored": 120,
              "success": 120
            },
            "operation_counts": {
              "chat:nonstream": 60,
              "chat:stream": 60,
              "responses:nonstream": 60,
              "responses:stream": 60
            },
            "scheduled_duration_seconds": 60.0,
            "elapsed_seconds": 60.12385,
            "completed_requests_per_second": 3.99176,
            "client_latency_ms": {
              "p50": 104.87,
              "p95": 130.731,
              "p99": 150.596
            },
            "nonstream_latency_ms": {
              "p50": 98.201,
              "p95": 131.759,
              "p99": 143.069
            },
            "sse_completion_ms": {
              "p50": 106.506,
              "p95": 126.629,
              "p99": 150.596
            },
            "max_scheduled_start_delay_ms": 5.284,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 4,
          "provider_requests_after": 244,
          "provider_requests_delta": 240,
          "drain_seconds": 21.277792,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 60.223787,
          "measurement_seconds": 84.624057,
          "spend_rows_before": 5,
          "spend_rows_after": 245,
          "spend_rows_inserted": 240,
          "database_rows_written": 2170,
          "database_rows_written_per_request": 9.041667,
          "postgres_tup_inserted": 1806,
          "postgres_tup_updated": 345,
          "postgres_tup_deleted": 19,
          "postgres_xact_commit": 290,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 3738569,
          "wal_bytes_per_request": 15577.370833,
          "wal_lsn_bytes": 3756792,
          "wal_records": 10178,
          "wal_fpi": 5,
          "postgres_docker_stats": {
            "sample_count": 31,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 2.189,
            "p95_cpu_percent": 3.85,
            "peak_cpu_percent": 4.53
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.013518146935685905,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 206,
            "sql_calls_per_request": 0.858333,
            "native_spend_insert_calls": 10,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 33,
            "observer_reset_calls_excluded": 1,
            "statement_count": 39
          }
        },
        {
          "profile": "responses-burst",
          "workload": {
            "request_count": 128,
            "expected_outcome_count": 128,
            "failure_count": 0,
            "http_status_counts": {
              "200": 128
            },
            "outcome_counts": {
              "restored": 128
            },
            "operation_counts": {
              "responses:stream": 128
            },
            "scheduled_duration_seconds": 0.0,
            "elapsed_seconds": 3.221523,
            "completed_requests_per_second": 39.73276,
            "client_latency_ms": {
              "p50": 2828.456,
              "p95": 3164.445,
              "p99": 3200.815
            },
            "nonstream_latency_ms": null,
            "sse_completion_ms": {
              "p50": 2828.456,
              "p95": 3164.445,
              "p99": 3200.815
            },
            "max_scheduled_start_delay_ms": 23.32,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 244,
          "provider_requests_after": 372,
          "provider_requests_delta": 128,
          "drain_seconds": 18.192266,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 3.288682,
          "measurement_seconds": 24.521207,
          "spend_rows_before": 245,
          "spend_rows_after": 373,
          "spend_rows_inserted": 128,
          "database_rows_written": 1036,
          "database_rows_written_per_request": 8.09375,
          "postgres_tup_inserted": 897,
          "postgres_tup_updated": 138,
          "postgres_tup_deleted": 1,
          "postgres_xact_commit": 177,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 2303448,
          "wal_bytes_per_request": 17995.6875,
          "wal_lsn_bytes": 2312568,
          "wal_records": 5053,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 3,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 0.147,
            "p95_cpu_percent": 0.41,
            "peak_cpu_percent": 0.41
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.012954733841651671,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 62,
            "sql_calls_per_request": 0.484375,
            "native_spend_insert_calls": 3,
            "native_spend_insert_rows": 128,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 29,
            "observer_reset_calls_excluded": 1,
            "statement_count": 27
          }
        },
        {
          "profile": "early-refusals",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "422": 240
            },
            "outcome_counts": {
              "expected_refusal": 240
            },
            "operation_counts": {
              "chat:nonstream": 240
            },
            "scheduled_duration_seconds": 30.0,
            "elapsed_seconds": 30.081599,
            "completed_requests_per_second": 7.978299,
            "client_latency_ms": {
              "p50": 73.657,
              "p95": 80.152,
              "p99": 99.174
            },
            "nonstream_latency_ms": {
              "p50": 73.657,
              "p95": 80.152,
              "p99": 99.174
            },
            "sse_completion_ms": null,
            "max_scheduled_start_delay_ms": 5.184,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 372,
          "provider_requests_after": 372,
          "provider_requests_delta": 0,
          "drain_seconds": 19.724619,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 30.148883,
          "measurement_seconds": 52.398967,
          "spend_rows_before": 373,
          "spend_rows_after": 613,
          "spend_rows_inserted": 240,
          "database_rows_written": 1470,
          "database_rows_written_per_request": 6.125,
          "postgres_tup_inserted": 1201,
          "postgres_tup_updated": 268,
          "postgres_tup_deleted": 1,
          "postgres_xact_commit": 715,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 1961595,
          "wal_bytes_per_request": 8173.3125,
          "wal_lsn_bytes": 1971944,
          "wal_records": 7626,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 16,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 0.829,
            "p95_cpu_percent": 2.13,
            "peak_cpu_percent": 2.13
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.014905162695918336,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 593,
            "sql_calls_per_request": 2.470833,
            "native_spend_insert_calls": 7,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 31,
            "observer_reset_calls_excluded": 1,
            "statement_count": 33
          }
        }
      ]
    }
  ],
  "finished_at": "2026-11-28T16:55:39.210700+00:00",
  "postprocessing": {
    "reprocessed_at": "2026-11-28T20:47:27.003192+00:00",
    "operation": "recomputed only derived card and native INSERT fields from unchanged raw pg_stat_statements",
    "reason": "full-run PostgreSQL normalized string literals and LiteLLM versions differ in optional public schema qualification; structural classifiers handle both",
    "measurement_driver_sha256": "f6ad39d1ea202a82c01612722a4e1a253b19990286a56357a0870db34382e440",
    "classifier_driver_sha256": "5c502fcf43e34b518251948ba5ff64bceb029fbd6cfa1178f8b6142f052b8d7b",
    "measurements_changed": false,
    "raw_statement_sha256": {
      "main/steady": "51a1a9e848eeea1097d28846bf8b2034f153b9cbeca7c3e37784c0372a8738ea",
      "main/responses-burst": "e6620dc3ee279225250550fd70e18618417c0d32aa39f70060b959e16345ca69",
      "main/early-refusals": "e6c09c999b8b1fc34be00112b7395efa0e4f1cb07d0a59c6d4ae4e9452e42174",
      "before/steady": "3f6419372e0ac67031ff5c169ee29aa9edce11a7e8fadbb134762b01cde54265",
      "before/responses-burst": "0f7fdf75f13ce056b8c580c7fe5e0f6baf4785fabf69e8bd8033f90fcd86b7c0",
      "before/early-refusals": "7ec541a9ee182628f3e0283f3fb974e65f3bf8996928bcabd8d466b9ef715887",
      "fixed/steady": "0d6d1875306eadb3117c2e865132cb234d7fde4c78b2c7b8b9dd59e20a5096e5",
      "fixed/responses-burst": "4da3e06572938fdce22c79bc88d3859237902e121fb1aa8a0df58a5cabbe3c3a",
      "fixed/early-refusals": "65e058ef65872eff2dbbb16f82cf5a8ed15e3ed1e0ca0f84ebd668f1c90488af"
    },
    "backup": "comparison.pre-reclassification.json"
  }
}
```

</details>

<details>
<summary>Снимок с ограниченным повтором 40001</summary>

```json
{
  "schema_version": 1,
  "started_at": "2026-11-28T22:02:32.297027+00:00",
  "parameters": {
    "units_per_request": 1000,
    "steady_requests": 240,
    "steady_scheduled_seconds": 60.0,
    "responses_burst_requests": 128,
    "responses_burst_scheduled_seconds": 0.0,
    "early_refusal_requests": 240,
    "early_refusal_scheduled_seconds": 30.0,
    "postgres": "16-alpine, 1 CPU, 1 GiB, pg_stat_statements.track=all",
    "litellm_container": "2 CPU, 2 GiB",
    "mock_provider_analyzer": "1 CPU, 512 MiB, response delay 20 ms",
    "load_generator": "prestarted Python threads, ready barrier before epoch, one worker per request",
    "max_allowed_start_delay_ms": 500.0,
    "proxy_batch_write_seconds": 10,
    "proxy_batch_write_max_jitter_seconds": 5,
    "scheduler_fence_seconds": 16,
    "card_update_quiet_seconds": 2.0,
    "measurement": "after warmup; bounded scheduler DML fence; graceful LiteLLM shutdown flush before final SQL/WAL",
    "observer_exclusion": "observer statements use postgres DB; exact spend count SELECT is excluded",
    "raw_content_retained": false
  },
  "harness": {
    "compose_sha256": "b6e8c30e7f872ba1d6db3c58df8a4cf4916c038111051bf091c3ce94400ddd9f",
    "config_sha256": "650b7e77dc065a0f9392979277aab3b7f89d2c08cdcf1d352203fb203eda4f3f",
    "mock_provider_sha256": "48e34d328ece6848bca0fa5df9072e782a3950ee3f0baf188a1c08fe7106e795",
    "driver_sha256": "5c502fcf43e34b518251948ba5ff64bceb029fbd6cfa1178f8b6142f052b8d7b"
  },
  "docker": {
    "ncpu": 4,
    "memory_bytes": 8320233472,
    "architecture": "aarch64",
    "operating_system": "Docker Desktop"
  },
  "runs": [
    {
      "label": "fixed",
      "requested_revision": "f330997438624750d1626141ffd153f12c5fcb6f",
      "sha": "f330997438624750d1626141ffd153f12c5fcb6f",
      "image": "ru-pr148-spend-load:fixed-f33099743862",
      "image_id": "sha256:40161240fe81f67ff9f0f069832ae8fff5d25bd15501fda1a3dadfa14b15dcb6",
      "profiles": [
        {
          "profile": "steady",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "200": 240
            },
            "outcome_counts": {
              "restored": 120,
              "success": 120
            },
            "operation_counts": {
              "chat:nonstream": 60,
              "chat:stream": 60,
              "responses:nonstream": 60,
              "responses:stream": 60
            },
            "scheduled_duration_seconds": 60.0,
            "elapsed_seconds": 60.133474,
            "completed_requests_per_second": 3.991121,
            "client_latency_ms": {
              "p50": 112.517,
              "p95": 132.534,
              "p99": 156.306
            },
            "nonstream_latency_ms": {
              "p50": 110.334,
              "p95": 125.75,
              "p99": 156.306
            },
            "sse_completion_ms": {
              "p50": 118.352,
              "p95": 135.313,
              "p99": 138.386
            },
            "max_scheduled_start_delay_ms": 10.26,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 4,
          "provider_requests_after": 244,
          "provider_requests_delta": 240,
          "drain_seconds": 19.911216,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 60.245851,
          "measurement_seconds": 82.78681,
          "spend_rows_before": 5,
          "spend_rows_after": 245,
          "spend_rows_inserted": 240,
          "database_rows_written": 2090,
          "database_rows_written_per_request": 8.708333,
          "postgres_tup_inserted": 1773,
          "postgres_tup_updated": 316,
          "postgres_tup_deleted": 1,
          "postgres_xact_commit": 291,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 3652923,
          "wal_bytes_per_request": 15220.5125,
          "wal_lsn_bytes": 3670208,
          "wal_records": 9877,
          "wal_fpi": 5,
          "postgres_docker_stats": {
            "sample_count": 31,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 2.325,
            "p95_cpu_percent": 3.46,
            "peak_cpu_percent": 7.02
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.016736721041459852,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 180,
            "sql_calls_per_request": 0.75,
            "native_spend_insert_calls": 9,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 31,
            "observer_reset_calls_excluded": 1,
            "statement_count": 38,
            "top_statements_by_calls": [
              {
                "calls": 18,
                "rows": 18,
                "total_exec_time_ms": 0.705915,
                "query": "INSERT INTO \"public\".\"LiteLLM_DailyGuardrailMetrics\" (\"guardrail_id\",\"date\",\"requests_evaluated\",\"passed_count\",\"blocked_count\",\"flagged_count\",\"created_at\",\"updated_at\") VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (\"guardrail_id\",\"date\") DO UPDATE SET \"requests_evaluated\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\" + $9), \"passed_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\" + $10), \"blocked_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"blocked_count\" + $11), \"flagged_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"flagged_count\" + $12), \"updated_at\" = $13 WHERE ((\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\" = $14 AND \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\" = $15) AND $16=$17) RETURNING \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\", \"publi"
              },
              {
                "calls": 14,
                "rows": 240,
                "total_exec_time_ms": 7.760753,
                "query": "SELECT delivery_id, attempts, accounting_payload::text AS accounting_payload\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state = $3 AND next_attempt_at <= CURRENT_TIMESTAMP\n  AND (attempts > $4) = $2::boolean\nORDER BY next_attempt_at, delivery_id LIMIT $1::integer FOR UPDATE SKIP LOCKED"
              },
              {
                "calls": 12,
                "rows": 0,
                "total_exec_time_ms": 0.278957,
                "query": "SELECT \"public\".\"LiteLLM_UserTable\".\"user_id\", \"public\".\"LiteLLM_UserTable\".\"budget_limits\", \"public\".\"LiteLLM_UserTable\".\"user_alias\", \"public\".\"LiteLLM_UserTable\".\"team_id\", \"public\".\"LiteLLM_UserTable\".\"sso_user_id\", \"public\".\"LiteLLM_UserTable\".\"organization_id\", \"public\".\"LiteLLM_UserTable\".\"object_permission_id\", \"public\".\"LiteLLM_UserTable\".\"password\", \"public\".\"LiteLLM_UserTable\".\"password_reset_required\", \"public\".\"LiteLLM_UserTable\".\"last_breach_check_at\", \"public\".\"LiteLLM_UserTable\".\"teams\", \"public\".\"LiteLLM_UserTable\".\"user_role\", \"public\".\"LiteLLM_UserTable\".\"max_budget\", \"public\".\"LiteLLM_UserTable\".\"spend\", \"public\".\"LiteLLM_UserTable\".\"user_email\", \"public\".\"LiteLLM_UserTable\".\"models\", \"public\".\"LiteLLM_UserTable\".\"metadata\", \"public\".\"LiteLLM_UserTable\".\"max_parallel_requests\", \"public\".\"LiteLLM_UserTable\".\"tpm_limit\", \"public\".\"LiteLLM_UserTable\".\"rpm_limit\", \"public\".\"LiteLLM_UserTable\".\"budget_duration\", \"public\".\"LiteLLM_UserTable\".\"budget_reset_at\", \"public\".\"L"
              },
              {
                "calls": 10,
                "rows": 0,
                "total_exec_time_ms": 0.063417,
                "query": "WITH candidates AS (\n    SELECT scope FROM \"LiteLLM_AutoRouterBaselineComparison\"\n    WHERE NOT retired AND revision <> published_revision\n      AND (attempted_at IS NULL OR attempted_at < CURRENT_TIMESTAMP - INTERVAL $1)\n    ORDER BY attempted_at NULLS FIRST, updated_at, scope LIMIT $2 FOR UPDATE SKIP LOCKED\n)\nUPDATE \"LiteLLM_AutoRouterBaselineComparison\" AS comparison\nSET attempted_at = CURRENT_TIMESTAMP FROM candidates\nWHERE comparison.scope = candidates.scope RETURNING comparison.scope"
              },
              {
                "calls": 10,
                "rows": 0,
                "total_exec_time_ms": 0.20704,
                "query": "UPDATE \"public\".\"LiteLLM_TagTable\" SET \"spend\" = (\"public\".\"LiteLLM_TagTable\".\"spend\" + $1), \"updated_at\" = $2 WHERE \"public\".\"LiteLLM_TagTable\".\"tag_name\" = $3 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 10,
                "rows": 10,
                "total_exec_time_ms": 0.405374,
                "query": "INSERT INTO \"public\".\"LiteLLM_DailyModelUsage\" (\"date\",\"model_group\",\"model\",\"custom_llm_provider\",\"task_type\",\"spend\",\"prompt_tokens\",\"completion_tokens\",\"request_count\",\"successful_requests\",\"failed_requests\",\"total_response_time_ms\",\"timed_requests\",\"created_at\",\"updated_at\") VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) ON CONFLICT (\"date\",\"model_group\",\"model\",\"custom_llm_provider\",\"task_type\") DO UPDATE SET \"spend\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"spend\" + $16), \"prompt_tokens\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"prompt_tokens\" + $17), \"completion_tokens\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"completion_tokens\" + $18), \"request_count\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"request_count\" + $19), \"successful_requests\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"successful_requests\" + $20), \"failed_requests\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"failed_requests\" + $21), \"total_response_time_ms\" = (\"public\".\"LiteLLM_DailyModelUsage\".\"total_response_time_ms\" + $22"
              },
              {
                "calls": 9,
                "rows": 240,
                "total_exec_time_ms": 13.380164,
                "query": "INSERT INTO \"LiteLLM_SpendLogDelivery\" (delivery_id, request_id, accounting_payload, is_batch) SELECT delivery_id, request_id, accounting_payload, is_batch FROM jsonb_to_recordset($1::jsonb) AS inputs(delivery_id text, request_id text, accounting_payload jsonb, is_batch boolean) ON CONFLICT (delivery_id) DO NOTHING RETURNING delivery_id"
              },
              {
                "calls": 9,
                "rows": 240,
                "total_exec_time_ms": 60.332336,
                "query": "INSERT INTO \"LiteLLM_SpendLogs\" (\"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"status\", \"mcp_namespaced_tool_name\", \"billing_agent_id\", \"agent_id\", \"proxy_server_request\", \"litellm_call_id\", \"created_at\", \"updated_at\") SELECT \"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"st"
              },
              {
                "calls": 7,
                "rows": 7,
                "total_exec_time_ms": 0.650541,
                "query": "SELECT COUNT(*) FILTER (WHERE state = $1) AS pending_count,\n    COUNT(*) FILTER (WHERE state = $2) AS parked_count,\n    COALESCE(EXTRACT($3 FROM CURRENT_TIMESTAMP - MIN(created_at) FILTER (WHERE state = $4)), $5)\n        AS oldest_pending_seconds\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state IN ($6, $7)"
              },
              {
                "calls": 7,
                "rows": 7,
                "total_exec_time_ms": 0.055001,
                "query": "SELECT $1"
              },
              {
                "calls": 7,
                "rows": 0,
                "total_exec_time_ms": 0.203,
                "query": "DELETE FROM \"LiteLLM_SpendLogDelivery\" WHERE delivery_id IN (SELECT delivery_id FROM \"LiteLLM_SpendLogDelivery\" WHERE state = $3 AND NOT is_batch AND applied_at < CURRENT_TIMESTAMP - make_interval(days => $1::integer) ORDER BY applied_at, delivery_id LIMIT $2::integer FOR UPDATE SKIP LOCKED)"
              },
              {
                "calls": 6,
                "rows": 0,
                "total_exec_time_ms": 0.139418,
                "query": "SELECT \"public\".\"LiteLLM_ShadowEvalJob\".\"id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"group_id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"target_type\", \"public\".\"LiteLLM_ShadowEvalJob\".\"target_id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"router_name\", \"public\".\"LiteLLM_ShadowEvalJob\".\"router_names\", \"public\".\"LiteLLM_ShadowEvalJob\".\"models\", \"public\".\"LiteLLM_ShadowEvalJob\".\"direction\", \"public\".\"LiteLLM_ShadowEvalJob\".\"baseline_model\", \"public\".\"LiteLLM_ShadowEvalJob\".\"judge_model\", \"public\".\"LiteLLM_ShadowEvalJob\".\"shadow_percentage\", \"public\".\"LiteLLM_ShadowEvalJob\".\"max_turns\", \"public\".\"LiteLLM_ShadowEvalJob\".\"max_budget\", \"public\".\"LiteLLM_ShadowEvalJob\".\"created_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"created_by\", \"public\".\"LiteLLM_ShadowEvalJob\".\"ends_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_by\" FROM \"public\".\"LiteLLM_ShadowEvalJob\" WHERE (\"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_at\" IS NULL AND \"public\".\"LiteLLM_ShadowEvalJob\".\"ends_at\" > $1) "
              },
              {
                "calls": 5,
                "rows": 20,
                "total_exec_time_ms": 0.902585,
                "query": "INSERT INTO \"LiteLLM_DailyTagSpend\" (\"id\", \"tag\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"request_id\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, $26::text, (NOW() AT TIME ZONE $105)), ($27::text, $28::text, $29"
              },
              {
                "calls": 5,
                "rows": 5,
                "total_exec_time_ms": 0.075415,
                "query": "SELECT set_config($2, $1::text, $3)"
              },
              {
                "calls": 5,
                "rows": 0,
                "total_exec_time_ms": 0.122876,
                "query": "UPDATE \"public\".\"LiteLLM_UserTable\" SET \"spend\" = (\"public\".\"LiteLLM_UserTable\".\"spend\" + $1), \"updated_at\" = $2 WHERE \"public\".\"LiteLLM_UserTable\".\"user_id\" = $3 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 5,
                "rows": 10,
                "total_exec_time_ms": 0.494749,
                "query": "INSERT INTO \"LiteLLM_DailyTeamSpend\" (\"id\", \"team_id\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, (NOW() AT TIME ZONE $51)), ($26::text, $27::text, $28::text, $29::text, $3"
              }
            ]
          }
        },
        {
          "profile": "responses-burst",
          "workload": {
            "request_count": 128,
            "expected_outcome_count": 128,
            "failure_count": 0,
            "http_status_counts": {
              "200": 128
            },
            "outcome_counts": {
              "restored": 128
            },
            "operation_counts": {
              "responses:stream": 128
            },
            "scheduled_duration_seconds": 0.0,
            "elapsed_seconds": 2.719232,
            "completed_requests_per_second": 47.072114,
            "client_latency_ms": {
              "p50": 2471.717,
              "p95": 2683.282,
              "p99": 2696.487
            },
            "nonstream_latency_ms": null,
            "sse_completion_ms": {
              "p50": 2471.717,
              "p95": 2683.282,
              "p99": 2696.487
            },
            "max_scheduled_start_delay_ms": 23.913,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 244,
          "provider_requests_after": 372,
          "provider_requests_delta": 128,
          "drain_seconds": 18.45881,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 2.785904,
          "measurement_seconds": 23.063874,
          "spend_rows_before": 245,
          "spend_rows_after": 373,
          "spend_rows_inserted": 128,
          "database_rows_written": 1034,
          "database_rows_written_per_request": 8.078125,
          "postgres_tup_inserted": 897,
          "postgres_tup_updated": 136,
          "postgres_tup_deleted": 1,
          "postgres_xact_commit": 168,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 2314189,
          "wal_bytes_per_request": 18079.601562,
          "wal_lsn_bytes": 2323360,
          "wal_records": 5036,
          "wal_fpi": 0,
          "postgres_docker_stats": {
            "sample_count": 2,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 2.075,
            "p95_cpu_percent": 2.37,
            "peak_cpu_percent": 2.37
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.01606372412746549,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 53,
            "sql_calls_per_request": 0.414062,
            "native_spend_insert_calls": 2,
            "native_spend_insert_rows": 128,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 29,
            "observer_reset_calls_excluded": 1,
            "statement_count": 26,
            "top_statements_by_calls": [
              {
                "calls": 11,
                "rows": 0,
                "total_exec_time_ms": 0.064712,
                "query": "SELECT \"public\".\"LiteLLM_UserTable\".\"user_id\", \"public\".\"LiteLLM_UserTable\".\"budget_limits\", \"public\".\"LiteLLM_UserTable\".\"user_alias\", \"public\".\"LiteLLM_UserTable\".\"team_id\", \"public\".\"LiteLLM_UserTable\".\"sso_user_id\", \"public\".\"LiteLLM_UserTable\".\"organization_id\", \"public\".\"LiteLLM_UserTable\".\"object_permission_id\", \"public\".\"LiteLLM_UserTable\".\"password\", \"public\".\"LiteLLM_UserTable\".\"password_reset_required\", \"public\".\"LiteLLM_UserTable\".\"last_breach_check_at\", \"public\".\"LiteLLM_UserTable\".\"teams\", \"public\".\"LiteLLM_UserTable\".\"user_role\", \"public\".\"LiteLLM_UserTable\".\"max_budget\", \"public\".\"LiteLLM_UserTable\".\"spend\", \"public\".\"LiteLLM_UserTable\".\"user_email\", \"public\".\"LiteLLM_UserTable\".\"models\", \"public\".\"LiteLLM_UserTable\".\"metadata\", \"public\".\"LiteLLM_UserTable\".\"max_parallel_requests\", \"public\".\"LiteLLM_UserTable\".\"tpm_limit\", \"public\".\"LiteLLM_UserTable\".\"rpm_limit\", \"public\".\"LiteLLM_UserTable\".\"budget_duration\", \"public\".\"LiteLLM_UserTable\".\"budget_reset_at\", \"public\".\"L"
              },
              {
                "calls": 6,
                "rows": 0,
                "total_exec_time_ms": 0.081916,
                "query": "WITH candidates AS (\n    SELECT scope FROM \"LiteLLM_AutoRouterBaselineComparison\"\n    WHERE NOT retired AND revision <> published_revision\n      AND (attempted_at IS NULL OR attempted_at < CURRENT_TIMESTAMP - INTERVAL $1)\n    ORDER BY attempted_at NULLS FIRST, updated_at, scope LIMIT $2 FOR UPDATE SKIP LOCKED\n)\nUPDATE \"LiteLLM_AutoRouterBaselineComparison\" AS comparison\nSET attempted_at = CURRENT_TIMESTAMP FROM candidates\nWHERE comparison.scope = candidates.scope RETURNING comparison.scope"
              },
              {
                "calls": 4,
                "rows": 0,
                "total_exec_time_ms": 0.063084,
                "query": "SELECT \"public\".\"LiteLLM_ShadowEvalJob\".\"id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"group_id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"target_type\", \"public\".\"LiteLLM_ShadowEvalJob\".\"target_id\", \"public\".\"LiteLLM_ShadowEvalJob\".\"router_name\", \"public\".\"LiteLLM_ShadowEvalJob\".\"router_names\", \"public\".\"LiteLLM_ShadowEvalJob\".\"models\", \"public\".\"LiteLLM_ShadowEvalJob\".\"direction\", \"public\".\"LiteLLM_ShadowEvalJob\".\"baseline_model\", \"public\".\"LiteLLM_ShadowEvalJob\".\"judge_model\", \"public\".\"LiteLLM_ShadowEvalJob\".\"shadow_percentage\", \"public\".\"LiteLLM_ShadowEvalJob\".\"max_turns\", \"public\".\"LiteLLM_ShadowEvalJob\".\"max_budget\", \"public\".\"LiteLLM_ShadowEvalJob\".\"created_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"created_by\", \"public\".\"LiteLLM_ShadowEvalJob\".\"ends_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_at\", \"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_by\" FROM \"public\".\"LiteLLM_ShadowEvalJob\" WHERE (\"public\".\"LiteLLM_ShadowEvalJob\".\"stopped_at\" IS NULL AND \"public\".\"LiteLLM_ShadowEvalJob\".\"ends_at\" > $1) "
              },
              {
                "calls": 4,
                "rows": 128,
                "total_exec_time_ms": 3.872999,
                "query": "SELECT delivery_id, attempts, accounting_payload::text AS accounting_payload\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state = $3 AND next_attempt_at <= CURRENT_TIMESTAMP\n  AND (attempts > $4) = $2::boolean\nORDER BY next_attempt_at, delivery_id LIMIT $1::integer FOR UPDATE SKIP LOCKED"
              },
              {
                "calls": 2,
                "rows": 128,
                "total_exec_time_ms": 4.859541,
                "query": "INSERT INTO \"LiteLLM_SpendLogDelivery\" (delivery_id, request_id, accounting_payload, is_batch) SELECT delivery_id, request_id, accounting_payload, is_batch FROM jsonb_to_recordset($1::jsonb) AS inputs(delivery_id text, request_id text, accounting_payload jsonb, is_batch boolean) ON CONFLICT (delivery_id) DO NOTHING RETURNING delivery_id"
              },
              {
                "calls": 2,
                "rows": 2,
                "total_exec_time_ms": 0.077167,
                "query": "SELECT COUNT(*) FILTER (WHERE state = $1) AS pending_count,\n    COUNT(*) FILTER (WHERE state = $2) AS parked_count,\n    COALESCE(EXTRACT($3 FROM CURRENT_TIMESTAMP - MIN(created_at) FILTER (WHERE state = $4)), $5)\n        AS oldest_pending_seconds\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state IN ($6, $7)"
              },
              {
                "calls": 2,
                "rows": 0,
                "total_exec_time_ms": 0.012666,
                "query": "UPDATE \"public\".\"LiteLLM_TagTable\" SET \"spend\" = (\"public\".\"LiteLLM_TagTable\".\"spend\" + $1), \"updated_at\" = $2 WHERE \"public\".\"LiteLLM_TagTable\".\"tag_name\" = $3 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 2,
                "rows": 2,
                "total_exec_time_ms": 0.065581,
                "query": "INSERT INTO \"public\".\"LiteLLM_DailyGuardrailMetrics\" (\"guardrail_id\",\"date\",\"requests_evaluated\",\"passed_count\",\"blocked_count\",\"flagged_count\",\"created_at\",\"updated_at\") VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (\"guardrail_id\",\"date\") DO UPDATE SET \"requests_evaluated\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\" + $9), \"passed_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\" + $10), \"blocked_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"blocked_count\" + $11), \"flagged_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"flagged_count\" + $12), \"updated_at\" = $13 WHERE ((\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\" = $14 AND \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\" = $15) AND $16=$17) RETURNING \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\", \"publi"
              },
              {
                "calls": 2,
                "rows": 0,
                "total_exec_time_ms": 0.074709,
                "query": "DELETE FROM \"LiteLLM_SpendLogDelivery\" WHERE delivery_id IN (SELECT delivery_id FROM \"LiteLLM_SpendLogDelivery\" WHERE state = $3 AND NOT is_batch AND applied_at < CURRENT_TIMESTAMP - make_interval(days => $1::integer) ORDER BY applied_at, delivery_id LIMIT $2::integer FOR UPDATE SKIP LOCKED)"
              },
              {
                "calls": 2,
                "rows": 128,
                "total_exec_time_ms": 25.027459,
                "query": "INSERT INTO \"LiteLLM_SpendLogs\" (\"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"status\", \"mcp_namespaced_tool_name\", \"billing_agent_id\", \"agent_id\", \"proxy_server_request\", \"litellm_call_id\", \"created_at\", \"updated_at\") SELECT \"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"st"
              },
              {
                "calls": 1,
                "rows": 1,
                "total_exec_time_ms": 0.01575,
                "query": "SELECT set_config($2, $1::text, $3)"
              },
              {
                "calls": 1,
                "rows": 0,
                "total_exec_time_ms": 0.01875,
                "query": "SELECT \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"access_group_name\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"spend\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"budget_id\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"created_at\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"created_by\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"updated_at\", \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"updated_by\" FROM \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\" WHERE $3=$4 ORDER BY \"public\".\"LiteLLM_ModelAccessGroupBudgetTable\".\"access_group_name\" ASC LIMIT $1 OFFSET $2 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 1,
                "rows": 0,
                "total_exec_time_ms": 0.010458,
                "query": "UPDATE \"public\".\"LiteLLM_UserTable\" SET \"spend\" = (\"public\".\"LiteLLM_UserTable\".\"spend\" + $1), \"updated_at\" = $2 WHERE \"public\".\"LiteLLM_UserTable\".\"user_id\" = $3 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 1,
                "rows": 1,
                "total_exec_time_ms": 0.125,
                "query": "INSERT INTO \"LiteLLM_DailyTeamSpend\" (\"id\", \"team_id\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, (NOW() AT TIME ZONE $26))\nON CONFLICT (\"team_id\", \"date\", \"api_key\", \"mode"
              },
              {
                "calls": 1,
                "rows": 100,
                "total_exec_time_ms": 1.665125,
                "query": "INSERT INTO \"public\".\"LiteLLM_SpendLogGuardrailIndex\" (\"start_time\",\"request_id\",\"guardrail_id\",\"policy_id\") VALUES ($1,$2,$3,$4), ($5,$6,$7,$8), ($9,$10,$11,$12), ($13,$14,$15,$16), ($17,$18,$19,$20), ($21,$22,$23,$24), ($25,$26,$27,$28), ($29,$30,$31,$32), ($33,$34,$35,$36), ($37,$38,$39,$40), ($41,$42,$43,$44), ($45,$46,$47,$48), ($49,$50,$51,$52), ($53,$54,$55,$56), ($57,$58,$59,$60), ($61,$62,$63,$64), ($65,$66,$67,$68), ($69,$70,$71,$72), ($73,$74,$75,$76), ($77,$78,$79,$80), ($81,$82,$83,$84), ($85,$86,$87,$88), ($89,$90,$91,$92), ($93,$94,$95,$96), ($97,$98,$99,$100), ($101,$102,$103,$104), ($105,$106,$107,$108), ($109,$110,$111,$112), ($113,$114,$115,$116), ($117,$118,$119,$120), ($121,$122,$123,$124), ($125,$126,$127,$128), ($129,$130,$131,$132), ($133,$134,$135,$136), ($137,$138,$139,$140), ($141,$142,$143,$144), ($145,$146,$147,$148), ($149,$150,$151,$152), ($153,$154,$155,$156), ($157,$158,$159,$160), ($161,$162,$163,$164), ($165,$166,$167,$168), ($169,$170,$171,$172), ($1"
              },
              {
                "calls": 1,
                "rows": 2,
                "total_exec_time_ms": 0.108584,
                "query": "INSERT INTO \"LiteLLM_DailyTagSpend\" (\"id\", \"tag\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"request_id\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, $26::text, (NOW() AT TIME ZONE $53)), ($27::text, $28::text, $29:"
              }
            ]
          }
        },
        {
          "profile": "early-refusals",
          "workload": {
            "request_count": 240,
            "expected_outcome_count": 240,
            "failure_count": 0,
            "http_status_counts": {
              "422": 240
            },
            "outcome_counts": {
              "expected_refusal": 240
            },
            "operation_counts": {
              "chat:nonstream": 240
            },
            "scheduled_duration_seconds": 30.0,
            "elapsed_seconds": 30.089717,
            "completed_requests_per_second": 7.976147,
            "client_latency_ms": {
              "p50": 78.515,
              "p95": 88.119,
              "p99": 126.192
            },
            "nonstream_latency_ms": {
              "p50": 78.515,
              "p95": 88.119,
              "p99": 126.192
            },
            "sse_completion_ms": null,
            "max_scheduled_start_delay_ms": 10.204,
            "max_allowed_start_delay_ms": 500.0,
            "schedule_violation_count": 0,
            "arrival_model": "independent_scheduled_offsets"
          },
          "provider_requests_before": 372,
          "provider_requests_after": 372,
          "provider_requests_delta": 0,
          "drain_seconds": 19.939554,
          "shutdown_exit_code": 0,
          "load_measurement_seconds": 30.173729,
          "measurement_seconds": 52.713276,
          "spend_rows_before": 373,
          "spend_rows_after": 613,
          "spend_rows_inserted": 240,
          "database_rows_written": 1627,
          "database_rows_written_per_request": 6.779167,
          "postgres_tup_inserted": 1259,
          "postgres_tup_updated": 310,
          "postgres_tup_deleted": 58,
          "postgres_xact_commit": 710,
          "postgres_xact_rollback": 0,
          "postgres_deadlocks": 0,
          "wal_bytes": 2138026,
          "wal_bytes_per_request": 8908.441667,
          "wal_lsn_bytes": 2151400,
          "wal_records": 8346,
          "wal_fpi": 1,
          "postgres_docker_stats": {
            "sample_count": 16,
            "unavailable_sample_count": 0,
            "mean_cpu_percent": 1.495,
            "p95_cpu_percent": 3.42,
            "peak_cpu_percent": 3.42
          },
          "postgres_cpu": {
            "available": true,
            "usage_cores": 0.016474032781689848,
            "throttled_seconds": 0.0,
            "throttled_period_fraction": 0.0,
            "quota_cores": 1.0
          },
          "sql": {
            "sql_calls_total": 569,
            "sql_calls_per_request": 2.370833,
            "native_spend_insert_calls": 5,
            "native_spend_insert_rows": 240,
            "card_update_calls": 0,
            "card_update_calls_per_request": 0.0,
            "card_update_rows": 0,
            "card_update_zero_row_attempts": 0,
            "observer_spend_count_calls_excluded": 31,
            "observer_reset_calls_excluded": 1,
            "statement_count": 31,
            "top_statements_by_calls": [
              {
                "calls": 240,
                "rows": 0,
                "total_exec_time_ms": 4.535003,
                "query": "SELECT \n                            v.*,\n                            t.spend AS team_spend, \n                            t.max_budget AS team_max_budget,\n                            t.soft_budget AS team_soft_budget,\n                            t.model_max_budget AS team_model_max_budget,\n                            t.tpm_limit AS team_tpm_limit,\n                            t.rpm_limit AS team_rpm_limit,\n                            t.tpd_limit AS team_tpd_limit,\n                            t.models AS team_models,\n                            t.metadata AS team_metadata,\n                            t.blocked AS team_blocked,\n                            t.team_alias AS team_alias,\n                            t.metadata AS team_metadata,\n                            t.members_with_roles AS team_members_with_roles,\n                            t.object_permission_id AS team_object_permission_id,\n                            t.organization_id as org_id,\n                            p.project_al"
              },
              {
                "calls": 240,
                "rows": 0,
                "total_exec_time_ms": 3.366377,
                "query": "SELECT \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"id\", \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"token\", \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"active_token_id\", \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"revoke_at\", \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"created_at\" FROM \"public\".\"LiteLLM_DeprecatedVerificationToken\" WHERE (\"public\".\"LiteLLM_DeprecatedVerificationToken\".\"token\" = $1 AND \"public\".\"LiteLLM_DeprecatedVerificationToken\".\"revoke_at\" > $2) LIMIT $3 OFFSET $4 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 10,
                "rows": 240,
                "total_exec_time_ms": 3.376374,
                "query": "SELECT delivery_id, attempts, accounting_payload::text AS accounting_payload\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state = $3 AND next_attempt_at <= CURRENT_TIMESTAMP\n  AND (attempts > $4) = $2::boolean\nORDER BY next_attempt_at, delivery_id LIMIT $1::integer FOR UPDATE SKIP LOCKED"
              },
              {
                "calls": 7,
                "rows": 0,
                "total_exec_time_ms": 0.051208,
                "query": "WITH candidates AS (\n    SELECT scope FROM \"LiteLLM_AutoRouterBaselineComparison\"\n    WHERE NOT retired AND revision <> published_revision\n      AND (attempted_at IS NULL OR attempted_at < CURRENT_TIMESTAMP - INTERVAL $1)\n    ORDER BY attempted_at NULLS FIRST, updated_at, scope LIMIT $2 FOR UPDATE SKIP LOCKED\n)\nUPDATE \"LiteLLM_AutoRouterBaselineComparison\" AS comparison\nSET attempted_at = CURRENT_TIMESTAMP FROM candidates\nWHERE comparison.scope = candidates.scope RETURNING comparison.scope"
              },
              {
                "calls": 6,
                "rows": 0,
                "total_exec_time_ms": 0.061792,
                "query": "SELECT \"public\".\"LiteLLM_UserTable\".\"user_id\", \"public\".\"LiteLLM_UserTable\".\"budget_limits\", \"public\".\"LiteLLM_UserTable\".\"user_alias\", \"public\".\"LiteLLM_UserTable\".\"team_id\", \"public\".\"LiteLLM_UserTable\".\"sso_user_id\", \"public\".\"LiteLLM_UserTable\".\"organization_id\", \"public\".\"LiteLLM_UserTable\".\"object_permission_id\", \"public\".\"LiteLLM_UserTable\".\"password\", \"public\".\"LiteLLM_UserTable\".\"password_reset_required\", \"public\".\"LiteLLM_UserTable\".\"last_breach_check_at\", \"public\".\"LiteLLM_UserTable\".\"teams\", \"public\".\"LiteLLM_UserTable\".\"user_role\", \"public\".\"LiteLLM_UserTable\".\"max_budget\", \"public\".\"LiteLLM_UserTable\".\"spend\", \"public\".\"LiteLLM_UserTable\".\"user_email\", \"public\".\"LiteLLM_UserTable\".\"models\", \"public\".\"LiteLLM_UserTable\".\"metadata\", \"public\".\"LiteLLM_UserTable\".\"max_parallel_requests\", \"public\".\"LiteLLM_UserTable\".\"tpm_limit\", \"public\".\"LiteLLM_UserTable\".\"rpm_limit\", \"public\".\"LiteLLM_UserTable\".\"budget_duration\", \"public\".\"LiteLLM_UserTable\".\"budget_reset_at\", \"public\".\"L"
              },
              {
                "calls": 5,
                "rows": 240,
                "total_exec_time_ms": 5.714625,
                "query": "INSERT INTO \"LiteLLM_SpendLogDelivery\" (delivery_id, request_id, accounting_payload, is_batch) SELECT delivery_id, request_id, accounting_payload, is_batch FROM jsonb_to_recordset($1::jsonb) AS inputs(delivery_id text, request_id text, accounting_payload jsonb, is_batch boolean) ON CONFLICT (delivery_id) DO NOTHING RETURNING delivery_id"
              },
              {
                "calls": 5,
                "rows": 5,
                "total_exec_time_ms": 0.251501,
                "query": "SELECT COUNT(*) FILTER (WHERE state = $1) AS pending_count,\n    COUNT(*) FILTER (WHERE state = $2) AS parked_count,\n    COALESCE(EXTRACT($3 FROM CURRENT_TIMESTAMP - MIN(created_at) FILTER (WHERE state = $4)), $5)\n        AS oldest_pending_seconds\nFROM \"LiteLLM_SpendLogDelivery\"\nWHERE state IN ($6, $7)"
              },
              {
                "calls": 5,
                "rows": 5,
                "total_exec_time_ms": 0.032208,
                "query": "SELECT $1"
              },
              {
                "calls": 5,
                "rows": 5,
                "total_exec_time_ms": 0.19775,
                "query": "INSERT INTO \"public\".\"LiteLLM_DailyGuardrailMetrics\" (\"guardrail_id\",\"date\",\"requests_evaluated\",\"passed_count\",\"blocked_count\",\"flagged_count\",\"created_at\",\"updated_at\") VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (\"guardrail_id\",\"date\") DO UPDATE SET \"requests_evaluated\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\" + $9), \"passed_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\" + $10), \"blocked_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"blocked_count\" + $11), \"flagged_count\" = (\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"flagged_count\" + $12), \"updated_at\" = $13 WHERE ((\"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\" = $14 AND \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\" = $15) AND $16=$17) RETURNING \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"guardrail_id\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"date\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"requests_evaluated\", \"public\".\"LiteLLM_DailyGuardrailMetrics\".\"passed_count\", \"publi"
              },
              {
                "calls": 5,
                "rows": 0,
                "total_exec_time_ms": 0.139751,
                "query": "DELETE FROM \"LiteLLM_SpendLogDelivery\" WHERE delivery_id IN (SELECT delivery_id FROM \"LiteLLM_SpendLogDelivery\" WHERE state = $3 AND NOT is_batch AND applied_at < CURRENT_TIMESTAMP - make_interval(days => $1::integer) ORDER BY applied_at, delivery_id LIMIT $2::integer FOR UPDATE SKIP LOCKED)"
              },
              {
                "calls": 5,
                "rows": 240,
                "total_exec_time_ms": 24.238292,
                "query": "INSERT INTO \"LiteLLM_SpendLogs\" (\"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"status\", \"mcp_namespaced_tool_name\", \"billing_agent_id\", \"agent_id\", \"proxy_server_request\", \"litellm_call_id\", \"created_at\", \"updated_at\") SELECT \"request_id\", \"call_type\", \"api_key\", \"spend\", \"total_tokens\", \"prompt_tokens\", \"completion_tokens\", \"startTime\", \"endTime\", \"request_duration_ms\", \"completionStartTime\", \"model\", \"model_id\", \"model_group\", \"custom_llm_provider\", \"api_base\", \"user\", \"metadata\", \"cache_hit\", \"cache_key\", \"request_tags\", \"team_id\", \"organization_id\", \"end_user\", \"requester_ip_address\", \"messages\", \"response\", \"session_id\", \"st"
              },
              {
                "calls": 3,
                "rows": 3,
                "total_exec_time_ms": 0.0325,
                "query": "SELECT set_config($2, $1::text, $3)"
              },
              {
                "calls": 3,
                "rows": 0,
                "total_exec_time_ms": 0.040667,
                "query": "UPDATE \"public\".\"LiteLLM_UserTable\" SET \"spend\" = (\"public\".\"LiteLLM_UserTable\".\"spend\" + $1), \"updated_at\" = $2 WHERE \"public\".\"LiteLLM_UserTable\".\"user_id\" = $3 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 3,
                "rows": 3,
                "total_exec_time_ms": 0.231249,
                "query": "INSERT INTO \"LiteLLM_DailyTeamSpend\" (\"id\", \"team_id\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, (NOW() AT TIME ZONE $26))\nON CONFLICT (\"team_id\", \"date\", \"api_key\", \"mode"
              },
              {
                "calls": 3,
                "rows": 0,
                "total_exec_time_ms": 0.032708,
                "query": "UPDATE \"public\".\"LiteLLM_VerificationToken\" SET \"spend\" = (\"public\".\"LiteLLM_VerificationToken\".\"spend\" + $1), \"total_spend\" = (\"public\".\"LiteLLM_VerificationToken\".\"total_spend\" + $2), \"last_active\" = $3, \"updated_at\" = $4 WHERE \"public\".\"LiteLLM_VerificationToken\".\"token\" = $5 /* traceparent=00-00000000000000000000000000000000-0000000000000000-01 */"
              },
              {
                "calls": 3,
                "rows": 3,
                "total_exec_time_ms": 0.164834,
                "query": "INSERT INTO \"LiteLLM_DailyUserSpend\" (\"id\", \"user_id\", \"date\", \"api_key\", \"model\", \"custom_llm_provider\", \"mcp_namespaced_tool_name\", \"endpoint\", \"model_group\", \"prompt_tokens\", \"completion_tokens\", \"api_requests\", \"successful_requests\", \"failed_requests\", \"cache_read_input_tokens\", \"cache_creation_input_tokens\", \"compression_saved_tokens\", \"total_response_time_ms\", \"timed_requests\", \"spend\", \"compression_savings_spend\", \"prompt_caching_savings_spend\", \"gateway_injected_caching_savings_spend\", \"autorouter_savings_spend\", \"guardrail_spend\", \"updated_at\")\nVALUES ($1::text, $2::text, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint, $15::bigint, $16::bigint, $17::bigint, $18::bigint, $19::bigint, $20::double precision, $21::double precision, $22::double precision, $23::double precision, $24::double precision, $25::double precision, (NOW() AT TIME ZONE $26))\nON CONFLICT (\"user_id\", \"date\", \"api_key\", \"mode"
              }
            ]
          }
        }
      ]
    }
  ],
  "finished_at": "2026-11-28T22:06:48.622831+00:00"
}
```

</details>
