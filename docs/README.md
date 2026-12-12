# Документация ru-llm-proxy

Выберите документ по задаче. Подробности не дублируются: поведение описано в
архитектуре, настройки — в справочнике конфигурации, API-запросы — в примерах,
а эксплуатационные процедуры — в профильных руководствах и мониторинге.

Команды без `TOPOLOGY` используют functional. На действующем production всегда
указывайте `TOPOLOGY=production`, фактический `STACK` и прежние `ENV_FILE`/
`TOPOLOGY_ENV`. [Выберите обновление по версии](upgrades/README.md).

## Начало работы

| Задача | Документ |
| --- | --- |
| Запустить проект и выполнить первый запрос | [Главный README](../README.md) |
| Понять компоненты, порядок проверок и границы данных | [Архитектура](architecture.md) |
| Настроить `.env` и Docker Compose | [Конфигурация](configuration.md) |
| Выбрать топологию, ресурсы и BLOCK/MASK | [Развёртывание](deployment.md) |
| Понять контракт Tiny2/Triton и отказы NER | [Модель и исполнение](ner-triton.md) |
| Выполнить запросы и проверить режимы | [Примеры API](examples.md) |

## Эксплуатация

| Задача | Документ |
| --- | --- |
| Управлять администраторами, ролями и ключами | [Администрирование](admin-access.md) |
| Подключить клиентское приложение | [Клиенты](clients/README.md) |
| Настроить метрики, журналы и разобрать HTTP 503 | [Мониторинг](monitoring.md) |
| Обновить или вернуть версию | [Переходы между выпусками и обновление компонентов](upgrades/README.md) |
| Запустить пул ChatGPT OAuth-подписок | [Интеграция codex-lb](codex-lb.md) |
| Закрепить провайдера модели за клиентским ключом | [Маршрутизация](routing.md) |
| Ограничить исходящие соединения | [Сетевые ограничения](egress-controls.md) |
| Запустить проект в изолированной корпоративной среде | [Изолированная среда](air-gapped.md) |
| Подготовить подтверждения для проверки | [Соответствие требованиям](compliance.md) |

## Клиенты

Общие правила доступа и перечень клиентов собраны в
[clients/README.md](clients/README.md). Прямые ссылки:

- [ZCode](clients/zcode.md)
- [Codex CLI и Codex App](clients/codex.md)
- [Claude Code и Anthropic Messages API](clients/claude-code.md)
- [Kilo Code](clients/kilo-code.md)
- [OpenCode](clients/opencode.md)
- [JWT/OIDC](clients/jwt.md)

## Технические материалы

Материалы в [`research/`](research/) фиксируют происхождение модели, результаты
сравнений и доказательства проверок. Они не являются инструкциями по эксплуатации.

| Материал | Назначение |
| --- | --- |
| [Происхождение модели](research/ner-model-provenance.md) | Закреплённая ревизия, хэши, лицензия и обновление |
| [Матрица тестов](research/ner-migration-test-coverage.md) | Команды и границы доказательств |
| [Качество Tiny2](research/tiny2-quality-comparison.md) | Сравнение с прежней моделью, улучшения и открытые пропуски |
| [Производительность](research/tiny2-capacity.md), [очереди](research/tiny2-queues.md) | Локальные измерения, не гарантия ёмкости 400 пользователей |
| [Производственное насыщение](research/production-capacity.md) | Локально воспроизведённые 503, сравнение профилей и границы выводов #116 |
| [Плотность вычислений](research/production-density-expanded.md) | Сравнение 12/6–24/12, измеренные пики CPU/RAM и границы выводов #116 |
| [Настройка вычислений](research/production-tuning.md) | Параллельность, пакеты и HTTP-пул: своевременность, задержки и ресурсные компромиссы #116 |
| [Постоянная нагрузка и кэш](research/production-steady-cache-corrected.md), [границы NER](research/ner-window-boundary-diagnostic.md) | Сравнение финалистов на одной исправленной сборке, всплески и оставшаяся приёмка #116 |
| [Большие входы и отмены](research/production-acceptance.md) | Приёмка финалиста до миллиона текстовых токенов, TCP-отключения и отказ реплик #116 |
| [Итоговый production](research/production-defaults.md) | Штатный профиль 2/24/12, проверка поставки и границы одноузлового выпуска #116 |
| [Двухузловая схема](research/production-two-node-design.md) | Роли primary/compute, маршрутизация, измерения и границы приёмки; [подключение B и откат](deployment.md#подключение-b-к-работающему-production) |
| [Проверка здоровья](research/production-two-node-health-fix.md), [межузловые соединения](research/production-two-node-idle-fix.md), [TCP-пробы](research/production-two-node-tcp-probes.md) | Испытательные исправления и открытые ограничения; не production-настройки |
| [Нагрузочный прототип](research/load-prototype.md) | Воспроизводимые испытания с имитацией провайдера |
| [Длинный контекст](research/long-context-benchmark.md) | Методика ручной проверки |
| [Отмена](research/nonstream-disconnect.md), [SSE](research/stream-disconnect.md) | История исправлений и границы транспорта |

Прежние [нагрузочный профиль](research/analyzer-load-profile.md),
[масштабирование](research/scaling-matrix.md),
[длинный контекст](research/long-context-baseline.md) и
[GPU-измерения](research/gpu-analyzer-benchmark.md) относятся к старой модели.
Их числа и команды не являются настройками Tiny2/Triton.

Экспериментальный каскад Base64 с фиксированной логистической регрессией,
воспроизводимое сравнение с политикой `content` — в [base64-logistic.md](base64-logistic.md).

## Правила поддержки

- Основной язык — русский; английские названия остаются у продуктов, API,
  параметров, полей и команд.
- Новую настройку описывайте в [configuration.md](configuration.md), а проверочный
  запрос — в [examples.md](examples.md).
- Метрики, события журналов и действия при сбоях описывайте в
  [monitoring.md](monitoring.md).
- Исторические отчёты храните в `research/` и не представляйте как актуальное
  руководство.
