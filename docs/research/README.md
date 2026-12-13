# Исследования и доказательства

Для установки используйте [руководство по развёртыванию](../deployment.md).
Команды, версии и выводы отчётов относятся к указанным в них сборкам.
Актуальные для планирования итоги нагрузочных опытов: [#114](https://github.com/vovkins/ru-llm-proxy/issues/114) и [#138](https://github.com/vovkins/ru-llm-proxy/issues/138).

[Оценщик и корпуса](../../presidio/evaluation/README.md) · [Машинные отчёты](../../presidio/evaluation/reports/) · [Сравнение Base64](../base64-logistic.md) · [Эксперимент с приглашениями терминала](../ner-shell-prompt-recheck.md)

[Старые адреса и наблюдения об отдельных правилах](rule-notes.md) ·
[Нагрузочные ориентиры и их ограничения](../capacity.md).

## Модель и оценка

| Материал | Область применимости |
| --- | --- |
| [Происхождение модели и контрольные суммы](ner-model-provenance.md) | Справочник, сверять с манифестом |
| [Синтетические примеры ДКБ](dkb-corpus.md) | 18 примеров и ограничения |
| [Выбор детерминированных правил](ner-deterministic-rule-review.md) | #67 |
| [Матрица проверок миграции](ner-migration-test-coverage.md) | #110, часть команд актуальна |
| [Сравнение качества BERT и Tiny2](tiny2-quality-comparison.md) | #110, исходные метрики и принятые ограничения |
| [Компоненты spaCy и обработка границ](tiny2-components.md) | #110, сравнение вариантов |

## Как воспроизвести измерения

| Материал | Область применимости |
| --- | --- |
| [Генератор и имитация провайдера](load-prototype.md) | Методика, не SLA |
| [Длинный контекст](long-context-benchmark.md) | Методика, единицы генератора не равны токенам LLM |

## Поставка и нагрузка

| Материал | Область применимости |
| --- | --- |
| [Выбор 2/24/12](production-defaults.md) | v0.6.0, один сервер |
| [Большой ввод, отмена и отказ реплик](production-acceptance.md) | #116, один сервер |
| [Смешанные истории и кэш после исправления](production-steady-cache-corrected.md) | #116, A и B здесь варианты одного узла |
| [Пакеты, параллельность и HTTP-пул](production-tuning.md) | #116, до поздних опытов A+B |
| [Сравнение 12/6 и 24/12](production-density-expanded.md) | #116, одноузловая переподписка |
| [Сравнение поведения Nginx при перегрузке](production-nginx-ab.md) | #116, стенд |
| [Выбор схемы A+B](production-two-node-design.md) | Прототип на базе v0.6.0 |
| [Отключение без потока](nonstream-disconnect.md) | LiteLLM 1.98.0 |
| [Отключение SSE](stream-disconnect.md) | LiteLLM 1.98.0 |

## Архив моделей и ранних проверок

| Материал | Область применимости |
| --- | --- |
| [Исходная точка DeepPavlov](ner-migration-baseline.md) | #67 |
| [Холодный запуск DeepPavlov](ner-migration-baseline-observations.md) | #67 |
| [Другая модель BERT](ner-migration-candidate.md) | #67 |
| [Наблюдения по кандидату](ner-migration-candidate-observations.md) | #67 |
| [Холодная приёмка BERT](ner-migration-cold-validation.md) | #67, не Tiny2 |
| [Имена и инструкции](ner-instruction-regressions.md) | #94, прежние веса |
| [Сравнение без spaCy](spacy-ablation.md) | #94, прежняя модель |
| [Дневник диагностики](release-040-followups.md) | v0.4.0 |
| [Проверка правил до Tiny2](pr108-local-acceptance.md) | PR #108 |
| [Исходное предложение Tiny2](ner-tiny2.md) | PR #109, ручная поставка не применяется |
| [Первый прототип Triton](ner-triton-integration.md) | PR #109 |
| [Прежняя ошибка границ окон](ner-window-boundary-diagnostic.md) | #116, до резервной обработки |

## Архив измерений

| Материал | Область применимости |
| --- | --- |
| [Профиль Analyzer](analyzer-load-profile.md) | Прежняя модель |
| [Исполнение на GPU](gpu-analyzer-benchmark.md) | Прежний PyTorch, не поддерживается |
| [Расчёт пользователей](scaling-matrix.md) | До Tiny2 |
| [Длинный контекст](long-context-baseline.md) | До Tiny2 |
| [Локальные показатели Tiny2](tiny2-capacity.md) | До v0.6.0 |
| [Короткие всплески](tiny2-queues.md) | До смены ресурсов production |
| [Первичная диагностика насыщения](production-capacity.md) | #116, локально |
| [Выбор профиля на ноутбуке](production-single-node.md) | #116, не итоговый выбор |
| [Прерванная серверная матрица](production-single-node-server.md) | #116, до выбора финалиста |
| [Повтор проверки памяти](production-triton-memory.md) | #116, частичный результат |
| [Начальная переподписка](production-overcommit.md) | #116, ранние варианты |
| [Диагностика ожидания пула](production-cache-pool.md) | #116, локально |
| [Прерванная серия кэша](production-steady-cache.md) | #116, до исправления границ |
| [Проверка готовности](production-two-node-health-fix.md) | #116, прототип |
| [Соединение на каждый запрос](production-two-node-idle-fix.md) | #116, прототип |
| [Задержка при разрыве связи](production-two-node-link-diagnostic.md) | #116, прототип |
| [Сетевые пробы](production-two-node-tcp-probes.md) | #116, не инструкция по настройке ОС |
