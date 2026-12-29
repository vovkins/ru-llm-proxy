"""Bounded public Analyzer startup diagnostics for logging and upgrade tools."""

STEPS = frozenset(("artifact", "manifest", "imports", "tokenizer", "local_config",
                   "triton_client", "triton_ready", "triton_config", "triton_contract",
                   "runtime_contract", "warmup"))
CAUSES = frozenset(("configuration", "io_error", "invalid_value", "dependency_import_failed",
                    "triton_overloaded", "triton_contract_invalid", "triton_unavailable",
                    "not_ready", "analysis_deadline_exceeded", "unexpected_failure",
                    "triton_inference_failed", "forward_pass_failed", "tokenizer_failed",
                    "triton_load_failed", "warmup_failed"))
FAILURES = frozenset({
    ("artifact_verification", "artifact_invalid"),
    ("model_validation", "manifest_contract_invalid"),
    ("triton_loading", "triton_load_failed"),
    ("triton_readiness", "triton_contract_invalid"),
    ("startup", "startup_failed"),
})
ACTIONS = frozenset("presidio_ner_startup_" + suffix for suffix in ("begin", "ready", "failed"))


def startup_event(doc):
    """Project legacy flat JSON or schema 1.0; never return raw error text."""
    if not isinstance(doc, dict):
        return None
    event = doc.get("event")
    if isinstance(event, dict):
        if doc.get("schema_version") != "1.0":
            return None
        fields = doc.get("analyzer")
        event = event.get("action")
    else:
        fields = doc
    if not isinstance(event, str) or event not in ACTIONS or not isinstance(fields, dict):
        return None
    result = {"event": event}
    if event.endswith("_failed"):
        phase, failure = fields.get("phase"), fields.get("failure_class")
        if isinstance(phase, str) and isinstance(failure, str) and (phase, failure) in FAILURES:
            result.update(phase=phase, failure_class=failure)
        for key, allowed in (("startup_step", STEPS), ("startup_cause", CAUSES)):
            value = fields.get(key)
            result[key] = value if isinstance(value, str) and value in allowed else "unknown"
    return result
