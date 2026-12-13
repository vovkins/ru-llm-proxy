# Защита данных

В MASK провайдер получает обработанные поля. В BLOCK обнаружение PII останавливает
запрос до провайдера. Проверки исходной и итоговой нагрузки действуют независимо
от этих режимов. [Порядок обработки](../architecture.md#порядок-защитных-слоёв)
и [примеры отказов](../examples.md#режим-блокировки-pii).

| Политика | Если включена блокировка |
| --- | --- |
| `REGULATED_TOPIC_POLICY_MODE` | `regulated_topic_policy_blocked`: сработало правило темы, а не распознавание PII |
| `PRE_EGRESS_POLICY_MODE` | `pre_egress_policy_blocked`: исходные данные остановлены до Analyzer |
| `FINAL_PAYLOAD_LEAK_CHECK_MODE` | `final_payload_leak_check_blocked`: в уже обработанной нагрузке остался признак секрета |

| Область | Что проверить |
| --- | --- |
| Сущности | [Типы и ограничения](../examples.md#поддерживаемые-сущности) · [Пороги](../configuration.md#калибровка-распознавателей) |
| Имена и границы | [Правило NER](../ner-triton.md#отказы-и-ограничения), [закрытые присваивания](../inline-boundary-recovery.md), [нумерация строк](../numbered-source-masking.md) |
| Организации | [Поля названий](../organization-field-detection.md), [форматы](../organization-field-formats.md), [критерий названия](../organization-identity-policy.md), [история достройки](../legal-organization-completion.md) |
| Секреты | [Пароли из знаков](../password-punctuation.md), [политики Base64](../base64-logistic.md), [дополнительный обработчик env](../env-assignment-masking-local.md) |
| Замены | [Словарные подстановки](../configuration.md#словарные-подстановки), [коллизии](../dictionary-collision-resolution.md), [поток и инструменты Messages](../anthropic-restoration.md) |

[Что доказывают тесты](../compliance.md) · [Ограничения доступа к журналам](../admin-access.md#доступ-к-monitor-и-logs)
