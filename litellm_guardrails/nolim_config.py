"""Optional LiteLLM startup configuration. No provider secrets are rendered."""

import copy
import hashlib
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit


OWNER = "ru-nolim-v1"
PREFIX = "ru:nolim:v1:"
SELECTION = Path("/app/nolim/selection.json")
TEMPLATE = Path("/app/nolim-legacy.yaml")


def oauth(row):
    params = row["litellm_params"]
    return (params.get("api_base") == "os.environ/CODEX_LB_BASE_URL"
            and params.get("api_key") == "os.environ/CODEX_LB_API_KEY")


def legacy_names():
    import yaml

    if not TEMPLATE.is_file():
        return set()
    config = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    return {row["model_name"] for row in config["model_list"] if oauth(row)}


def origin():
    return hashlib.sha256(os.environ["OPENAI_NOLIM_BASE_URL"].encode()).hexdigest()


def selection():
    if not SELECTION.exists():
        return set()
    state = json.loads(SELECTION.read_text(encoding="utf-8"))
    names = set(state["claimed"])
    if state["origin"] != origin() or not names.issubset(legacy_names()):
        raise ValueError("Review NOLIM selection before switching provider or template")
    return names


def check_database(config, claimed):
    """Opt-in must not silently activate dormant DB routes or config overrides."""
    import psycopg

    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=8) as db:
        db.read_only = True
        tables = {name for name, in db.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        )}
        if "LiteLLM_Config" in tables:
            keys = {key for key, in db.execute('SELECT param_name FROM "LiteLLM_Config"')}
            if keys.intersection({"general_settings", "litellm_settings", "router_settings",
                                  "model_list", "guardrails"}):
                raise ValueError("Review pre-existing LiteLLM database settings before enabling NOLIM")
        if "LiteLLM_ProxyModelTable" not in tables:
            return
        reserved = {row["model_name"] for row in config["model_list"]
                    if not oauth(row) or row["model_name"] not in claimed}
        for name, model_id, info in db.execute(
            'SELECT model_name, model_id, model_info FROM "LiteLLM_ProxyModelTable"'
        ):
            if (not isinstance(info, dict) or info.get("ru_managed_by") != OWNER
                    or not model_id.startswith("nolim-") or not model_id.endswith("-" + name)
                    or name in reserved or name.startswith("clb-")):
                raise ValueError("Review existing database models before enabling NOLIM")


def valid_base(base):
    if not isinstance(base, str) or not base.isascii() or any(c in base for c in "?#\\"):
        return False
    try:
        parts = urlsplit(base)
        return bool(parts.scheme == "https" and parts.hostname and parts.path == "/v1"
                    and parts.username is None and parts.port != 0
                    and all(32 < ord(char) < 127 for char in base))
    except ValueError:
        return False


def configure(config, claimed=()):
    models = []
    for row in config["model_list"]:
        if not oauth(row):
            models.append(row)
            continue
        # Keep the original upstream ID and credentials. Only the public
        # selector changes; the operator explicitly approves each overlap.
        alias = copy.deepcopy(row)
        alias["model_name"] = "clb-" + row["model_name"]
        alias["model_info"]["id"] = "clb-" + row["model_info"]["id"]
        alias["model_info"]["access_groups"] = ["openai-clb", "standard"]
        models.append(alias)
        if row["model_name"] not in claimed:
            row["model_info"]["access_groups"] = ["openai", "openai-clb", "standard"]
            models.append(row)
    config["model_list"] = models
    # The built-in session pin is claimed after selection. Keep the original
    # caller pin only for groups without an explicit policy (not GLM).
    router = config.get("router_settings", {})
    checks = router.get("optional_pre_call_checks", [])
    if "deployment_affinity" in checks:
        checks.remove("deployment_affinity")
        groups = router.setdefault("model_group_affinity_config", {})
        for row in models:
            groups.setdefault(row["model_name"], ["deployment_affinity"])
    config["general_settings"]["store_model_in_db"] = True
    # The stock discovery loop bypasses deployment hooks (including revocation).
    config["general_settings"]["disable_model_info_refresh"] = True
    config["litellm_settings"]["callbacks"].insert(0, "litellm_guardrails.nolim.guard")
    return config


@contextmanager
def cli_config():
    import yaml

    if not valid_base(os.getenv("OPENAI_NOLIM_BASE_URL")):
        raise ValueError("Expected HTTPS OPENAI_NOLIM_BASE_URL ending in /v1")
    index = sys.argv.index("--config") + 1
    original = sys.argv[index]
    config = yaml.safe_load(Path(original).read_text(encoding="utf-8"))
    claimed = selection()
    check_database(config, claimed)
    configure(config, claimed)
    with tempfile.TemporaryDirectory(prefix="nolim-") as root:
        path = Path(root) / "config.yaml"
        path.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding="utf-8")
        sys.argv[index] = str(path)
        try:
            yield
        finally:
            sys.argv[index] = original
