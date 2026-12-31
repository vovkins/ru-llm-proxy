from unittest.mock import AsyncMock, Mock

import pytest

from litellm_guardrails.nolim_import import apply_keys, parse_keys, read_keys


def test_import_permission_and_legacy_prefix(tmp_path):
    path = tmp_path / "synthetic.env"
    path.write_text("# operator file\nLEGACY_API_KEY_004=a=b\nLEGACY_API_KEY_001=sample\n")
    path.chmod(0o644)
    with pytest.raises(ValueError, match="0600"):
        read_keys(path, "LEGACY")
    path.chmod(0o600)
    assert read_keys(path, "LEGACY") == {"nolim-004": "a=b", "nolim-001": "sample"}
    with pytest.raises(ValueError):
        read_keys(path, "NOLIM")
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        read_keys(link, "LEGACY")


@pytest.mark.parametrize("lines", [
    [], ["# comment"], ["NOLIM_API_KEY_001="], ["NOLIM_API_KEY_001=***"],
    ["NOLIM_API_KEY_1=private"], ["NOLIM_API_KEY_0001=private"],
    ["NOLIM_API_KEY_001=private", "NOLIM_API_KEY_001=other"],
    ["NOLIM_API_KEY_001=private", "NOLIM_API_KEY_002=private"],
    ["NOLIM_API_KEY_001=$(private)"], ["NOLIM_API_KEY_001=os.environ/private"],
    ["NOLIM_API_KEY_001=oidc/env/private"], ["NOLIM_API_KEY_001=private value"],
])
def test_bad_import_does_not_print_secret(lines):
    with pytest.raises(ValueError) as error:
        parse_keys(lines)
    assert "private" not in str(error.value)


@pytest.mark.asyncio
async def test_create_only_never_overwrites_an_existing_ui_slot():
    slots = {"nolim-001": "old", "nolim-002": "synthetic"}
    records = [{"credential_name": "nolim-001"}]
    client = AsyncMock()
    response = Mock()
    response.json.return_value = {"credentials": records}
    client.get.return_value = client.post.return_value = response
    assert await apply_keys(client, slots) == 1
    client.post.assert_awaited_once_with("/credentials", json={
        "credential_name": "nolim-002", "credential_info": {"custom_llm_provider": "openai"},
        "credential_values": {"api_key": "synthetic"},
    })
    records.append({"credential_name": "nolim-002"})
    assert await apply_keys(client, slots) == 0
    client.post.assert_awaited_once()
