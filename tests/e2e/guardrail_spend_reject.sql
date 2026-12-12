-- Install only during the writer-failure scenario in the disposable UI DB.
CREATE FUNCTION reject_guardrail_spend_insert()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    call_id uuid;
BEGIN
    -- Raise after examining the entire batch so native retries of older rows
    -- cannot hide a new INSERT attempt. Server logs survive the rollback.
    FOR call_id IN
        SELECT (metadata->>'litellm_call_id')::uuid FROM rejected_rows
    LOOP
        RAISE LOG 'guardrail_e2e_spend_insert_rejected %', call_id;
    END LOOP;
    RAISE EXCEPTION USING ERRCODE = 'P0156', MESSAGE = 'guardrail_e2e_spend_insert_rejected';
END;
$$;

CREATE TRIGGER reject_guardrail_spend_insert
AFTER INSERT ON "LiteLLM_SpendLogs"
REFERENCING NEW TABLE AS rejected_rows
FOR EACH STATEMENT
EXECUTE FUNCTION reject_guardrail_spend_insert();
