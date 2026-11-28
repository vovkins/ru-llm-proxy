-- Disposable PostgreSQL fault injector for native spend-log batch retries.
-- Never mount this file in the production or load-test database.
CREATE TABLE IF NOT EXISTS guardrail_spend_serialization_fault (
    litellm_call_id text PRIMARY KEY,
    failures integer NOT NULL CHECK (failures > 0)
);
CREATE SEQUENCE IF NOT EXISTS guardrail_spend_serialization_attempt MINVALUE 0;

CREATE OR REPLACE FUNCTION arm_guardrail_spend_serialization_fault(
    target_call_id text,
    failure_count integer DEFAULT 1
) RETURNS void
LANGUAGE plpgsql
AS $$
BEGIN
    INSERT INTO guardrail_spend_serialization_fault (litellm_call_id, failures)
    VALUES (target_call_id, failure_count)
    ON CONFLICT (litellm_call_id) DO UPDATE SET failures = EXCLUDED.failures;
    PERFORM setval('guardrail_spend_serialization_attempt', 1, false);
END;
$$;

CREATE OR REPLACE FUNCTION inject_guardrail_spend_serialization_fault()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    call_id text := NEW.metadata->>'litellm_call_id';
    failure_count integer;
    attempt bigint;
BEGIN
    SELECT failures INTO failure_count
    FROM guardrail_spend_serialization_fault
    WHERE litellm_call_id = call_id;
    IF failure_count IS NULL THEN
        RETURN NEW;
    END IF;
    -- nextval is not rolled back with the failed INSERT transaction.
    attempt := nextval('guardrail_spend_serialization_attempt');
    IF attempt <= failure_count THEN
        RAISE EXCEPTION 'guardrail test serialization failure for call %', call_id
            USING ERRCODE = '40001';
    END IF;
    DELETE FROM guardrail_spend_serialization_fault WHERE litellm_call_id = call_id;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS inject_guardrail_spend_serialization_fault ON "LiteLLM_SpendLogs";
CREATE TRIGGER inject_guardrail_spend_serialization_fault
BEFORE INSERT ON "LiteLLM_SpendLogs"
FOR EACH ROW
EXECUTE FUNCTION inject_guardrail_spend_serialization_fault();
