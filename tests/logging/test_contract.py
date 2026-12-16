"""Contract drift must fail CI before valid records are discarded."""

import ast
import json
import logging
from pathlib import Path

import pytest

from ru_llm_logging import Event, Settings, StructuredFormatter
from ru_llm_logging.contract import ACTIONS


def literal_actions(node):
    if isinstance(node, ast.IfExp):
        yield from literal_actions(node.body)
        yield from literal_actions(node.orelse)
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value


def test_project_actions_have_collector_entries():
    transform = Path("monitoring/vector-transform.yaml").read_text()
    actions, _ = json.JSONDecoder().raw_decode(transform.split("actions = ", 1)[1])
    assert set(actions) == ACTIONS
    positions = {"emit": 2, "_safe_log": 1, "_log": 0, "Event": 0}
    for directory in ("litellm_guardrails", "presidio", "presidio/ner", "ru_llm_logging"):
        for path in Path(directory).glob("*.py"):
            for call in ast.walk(ast.parse(path.read_text())):
                if not isinstance(call, ast.Call):
                    continue
                name = getattr(call.func, "id", getattr(call.func, "attr", None))
                index = positions.get(name)
                if index is None or index >= len(call.args):
                    continue
                for action in literal_actions(call.args[index]):
                    assert action in ACTIONS, (path, call.lineno, action)


@pytest.mark.parametrize("invalid", [True, -1, 0.5, 2**63, "PRIVATE"])
def test_env_assignment_counts_are_bounded_and_version_is_fixed(invalid):
    formatter = StructuredFormatter("litellm", Settings())
    fields = {"value_count": invalid, "name_count": 0, "policy_version": "PRIVATE",
              "names": ["PRIVATE"], "values": ["PRIVATE"]}
    event = Event("env_assignment_masked", fields)
    line = formatter.format(logging.LogRecord("test", logging.INFO, "", 0, event, (), None))
    assert "PRIVATE" not in line
    assert json.loads(line)["guardrail"] == {"name_count": 0}
