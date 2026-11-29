#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
export PRE_EGRESS_PROXY_PORT=127.0.0.1:0
compose=(docker compose -p "ru-guardrail-ui-$$" -f "$root/tests/e2e/docker-compose.pre-egress-proxy.yml"
         -f "$root/tests/e2e/docker-compose.guardrail-ui.yml")
node -e 'require("playwright")'
node "$root/tests/e2e/check_guardrail_card.cjs" "$root/litellm/dashboard/ru_guardrail_card.js"
trap '"${compose[@]}" down -v --remove-orphans >/dev/null' EXIT

run_suite() {
    export STORE_PROMPTS_IN_SPEND_LOGS="$1"
    "${compose[@]}" up --build -d --wait
    base="http://$("${compose[@]}" port litellm 4000)"
    curl --retry 180 --retry-delay 1 --retry-all-errors -fsS "$base/health/liveliness" >/dev/null
    # LiteLLM creates its schema during startup; install the first-INSERT witness
    # only in this disposable functional database, before any measured request.
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_snapshot.sql"
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_serialization_fault.sql"
    python3 "$root/tests/e2e/check_guardrail_spend.py" "$base" "${compose[@]}"
    node "$root/tests/e2e/check_guardrail_ui.cjs" "$base"
    if test "$STORE_PROMPTS_IN_SPEND_LOGS" = false; then
        # Confirm storage, independently of the UI API, has only redacted responses.
        count=$("${compose[@]}" exec -T db psql -qtAX -U postgres -c "
            SELECT count(*) FROM \"LiteLLM_SpendLogs\",
            LATERAL jsonb_array_elements(metadata::jsonb->'guardrail_information') AS card
            WHERE card->>'guardrail_mode' = 'pre_call'
              AND card->>'guardrail_response' = 'REDACTED_BY_LITELM'
              AND card::text !~ 'UI_FIXTURE_|ui_private_value';")
        test "$count" -ge 5
    else
        # Unredacted mode may retain the safe response object, never the dictionary ID/source.
        count=$("${compose[@]}" exec -T db psql -qtAX -U postgres -c "
            SELECT count(*) FROM \"LiteLLM_SpendLogs\",
            LATERAL jsonb_array_elements(metadata::jsonb->'guardrail_information') AS card
            WHERE card->>'guardrail_name' = 'test-dictionary'
              AND card->'guardrail_response'->>'policy_result' = 'dictionary_substituted'
              AND card::text !~ 'ui_private_value';")
        test "$count" -ge 1
    fi
    "${compose[@]}" down -v --remove-orphans >/dev/null
}

run_disabled_suite() {
    scenario="$1"
    export STORE_PROMPTS_IN_SPEND_LOGS=false
    export DISABLE_SPEND_LOGS="$2"
    export DISABLE_ERROR_LOGS="$3"
    "${compose[@]}" up --build -d --wait
    base="http://$("${compose[@]}" port litellm 4000)"
    curl --retry 180 --retry-delay 1 --retry-all-errors -fsS "$base/health/liveliness" >/dev/null
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_snapshot.sql"
    python3 "$root/tests/e2e/check_guardrail_spend.py" --scenario "$scenario" "$base" "${compose[@]}"
    "${compose[@]}" down -v --remove-orphans >/dev/null
}

run_serialization_suite() {
    export STORE_PROMPTS_IN_SPEND_LOGS=false
    export SPEND_LOG_WRITE_BATCH_MAX_ROWS=2
    export SPEND_LOG_QUEUE_MAX_BYTES=64000000
    "${compose[@]}" up --build -d --wait
    base="http://$("${compose[@]}" port litellm 4000)"
    curl --retry 180 --retry-delay 1 --retry-all-errors -fsS "$base/health/liveliness" >/dev/null
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_snapshot.sql"
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_serialization_fault.sql"
    python3 "$root/tests/e2e/check_guardrail_spend.py" --scenario serialization-responses-sse "$base" "${compose[@]}"
    python3 "$root/tests/e2e/check_guardrail_spend.py" --scenario serialization-retry "$base" "${compose[@]}"
    "${compose[@]}" down -v --remove-orphans >/dev/null
}

run_recovery_suite() {
    export STORE_PROMPTS_IN_SPEND_LOGS=false
    export SPEND_LOG_WRITE_BATCH_MAX_ROWS=2
    export SPEND_LOG_QUEUE_MAX_BYTES=40000
    "${compose[@]}" up --build -d --wait
    base="http://$("${compose[@]}" port litellm 4000)"
    curl --retry 180 --retry-delay 1 --retry-all-errors -fsS "$base/health/liveliness" >/dev/null
    "${compose[@]}" exec -T db psql -v ON_ERROR_STOP=1 -U postgres \
        < "$root/tests/e2e/guardrail_spend_snapshot.sql"
    python3 "$root/tests/e2e/check_guardrail_spend.py" --scenario writer-recovery "$base" "${compose[@]}"
    "${compose[@]}" down -v --remove-orphans >/dev/null
}

run_suite false
run_suite true
run_disabled_suite spend-disabled true false
run_disabled_suite error-disabled false true
run_serialization_suite
run_recovery_suite
