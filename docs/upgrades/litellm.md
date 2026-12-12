# Миграция PostgreSQL LiteLLM

[Выбор версии](README.md) · [Подготовка установки](../deployment.md#применение-к-существующей-установке)

При переходе с LiteLLM `1.98.0` на закреплённую в проекте `1.111.0` новый
процесс LiteLLM применяет штатные миграции PostgreSQL при запуске. Схему
вручную не меняйте. Этот порядок относится к обновлению LiteLLM и его
guardrail-кода без смены топологии. В схеме A+B выполняйте его только на A:
узел B не запускает LiteLLM и не мигрирует его базу.

1. Зафиксируйте исходную ревизию, ID образа LiteLLM и действующий контекст
   Compose (`COMPOSE_PROJECT_NAME`, `STACK`, `TOPOLOGY`, `ENV_FILE`, при
   наличии `TOPOLOGY_ENV`, `NODE_ROLE` и `NODE_CONFIG`). Сохраните рабочие
   файлы и секреты вне Git. Экспортируйте прежние параметры запуска в одной
   оболочке Bash до выполнения команд ниже. Не запускайте `make setup` и не меняйте ключи,
   соль или URL базы при обновлении.
2. Закройте пользовательский трафик на всех входах, включая прямой порт
   LiteLLM, дождитесь завершения запросов и SSE, затем остановите все
   экземпляры LiteLLM, которые пишут в эту БД. PostgreSQL оставьте запущенным.
   Для встроенного сервиса `db` сохраните дамп до первого запуска новой версии.
   Задайте `BACKUP` как новый защищённый каталог вне репозитория:

   ```bash
   (
     set -euo pipefail
     umask 077
     : "${BACKUP:?Укажите новый защищённый каталог для резервной копии}"
     mkdir "$BACKUP"
     python3 scripts/deployment.py compose stop litellm
     python3 scripts/deployment.py compose exec -T db sh -c \
       'exec pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' > "$BACKUP/litellm.dump"
     test -s "$BACKUP/litellm.dump"
     python3 scripts/deployment.py compose exec -T db pg_restore --list \
       < "$BACKUP/litellm.dump" > "$BACKUP/litellm.dump.list"
     test -s "$BACKUP/litellm.dump.list"
   )
   ```

   Если `LITELLM_DB_URL` указывает на внешнюю PostgreSQL, получите и проверьте
   резервную копию именно этой базы по процедуре её оператора, а не дамп
   локального `db`. Проверка оглавления дампа подтверждает его читаемость,
   но не заменяет проверку восстановления.
3. Переключите файлы проекта на целевой выпуск в том же рабочем каталоге.
   Не меняйте Compose-проект и его тома. Убедитесь, что новый
   `litellm/Dockerfile` закрепляет `1.111.0`, а `litellm_guardrails/` относится
   к тому же выпуску: этот каталог монтируется в контейнер. С закрытым
   трафиком запустите обновление:

   ```bash
   python3 scripts/deployment.py compose config --quiet
   : "${STACK:?Укажите состав установки}"
   make update-litellm
   make health
   ```

   `update-litellm` собирает LiteLLM из закреплённого базового образа и
   применяет его к существующему проекту, не пересоздавая PostgreSQL, Redis
   или вычислительный пул. Не используйте `make restart`, `down -v` или
   `clean` вместо этой команды. В изолированном контуре заранее обеспечьте
   доступ к закреплённому базовому образу.
4. До возврата трафика убедитесь, что все экземпляры работают на `1.111.0`,
   а в журнале запуска нет ошибки или незавершённой миграции:

   ```bash
   (
     set -euo pipefail
     ids=$(python3 scripts/deployment.py compose ps --quiet litellm)
     test -n "$ids"
     for id in $ids; do
       docker exec "$id" python -c \
         'from importlib.metadata import version; assert version("litellm") == "1.111.0"'
     done
   )
   ```

   Проверьте существующим виртуальным ключом запрос с действующей политикой
   защиты; проверьте также прежнюю команду, бюджеты и хотя бы одну старую
   spend-запись. Новые карточки проверяйте на синтетических запросах, не
   переключая боевой режим ради проверки. Старые строки не получают карточки
   задним числом.
   Сверьте [границы доступа к Monitor и содержимому Logs](../admin-access.md#доступ-к-monitor-и-logs).
   При ошибке не возвращайте трафик и не запускайте старую версию на
   мигрированной схеме без отдельной проверки совместимости.

## Для разработчика: другая версия LiteLLM

Основа LiteLLM закреплена по версии `1.111.0` и SHA-256 в
`litellm/Dockerfile`; тестовые зависимости и образы используют ту же версию.
Перед обновлением измените тег и digest в Dockerfile и тестовых Compose-файлах,
а также версию `litellm` в `tests/requirements-guardrails.txt`. Проверьте
`make test-guardrail` и `make test-flow` с пересобранным тестовым образом.

Проверяйте изменение на отдельном стенде с копией схемы и синтетическими
данными. Команды ниже предполагают базовый functional и работающий PostgreSQL.
Соблюдайте условия миграции выше, не повторяйте обновление дважды. Запуск проверок с внешними моделями требует
доступа и расходует квоту. Не используйте рабочие диалоги.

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
10. При регрессии оставьте вход закрытым. [Проверьте совместимость схемы БД](README.md#до-и-после-работ)
    перед возвратом версии: один старый образ не отменяет миграции.

Изменения `presidio/Dockerfile` или зависимостей Analyzer требуют `make build`;
изменения `.env` или `litellm-config.yaml` — пересоздания соответствующего
сервиса.

`codex-lb` закреплён отдельно и не обновляется командой `make update-litellm`.
Его обновление, резервное копирование и откат описаны в
[codex-lb.md](../codex-lb.md#обновление).
