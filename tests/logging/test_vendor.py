import json
import subprocess
import sys


def test_vendor_opaque_migration_output_and_exit_code():
    result = subprocess.run(
        [sys.executable, "-m", "ru_llm_logging.vendor", "codex-lb", sys.executable, "-c",
         """import sys
print('{"type":"access","client":"PRIVATE","status":401,"request_id":"PRIVATE"}')
print('E: PRIVATE', file=sys.stderr)
sys.exit(23)"""],
        capture_output=True, timeout=10,
    )
    assert result.returncode == 23
    assert b"PRIVATE" not in result.stdout and not result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(row.get("http", {}).get("response", {}).get("status_code") == 401 for row in rows)
    assert any(row["log"]["level"] == "ERROR" for row in rows)
