-- Disposable functional-stack witness of the first native INSERT per call.
-- Never mount this file in the production or load-test database.
CREATE TABLE IF NOT EXISTS guardrail_spend_first_insert (
    litellm_call_id text PRIMARY KEY,
    spend_row jsonb NOT NULL,
    observed_at timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION capture_first_guardrail_spend_insert()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    call_id text := NEW.metadata->>'litellm_call_id';
BEGIN
    IF call_id IS NOT NULL THEN
        INSERT INTO guardrail_spend_first_insert (litellm_call_id, spend_row)
        VALUES (call_id, to_jsonb(NEW))
        ON CONFLICT (litellm_call_id) DO NOTHING;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS capture_first_guardrail_spend_insert ON "LiteLLM_SpendLogs";
CREATE TRIGGER capture_first_guardrail_spend_insert
AFTER INSERT ON "LiteLLM_SpendLogs"
FOR EACH ROW
EXECUTE FUNCTION capture_first_guardrail_spend_insert();
