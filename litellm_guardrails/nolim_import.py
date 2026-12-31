"""Explicit one-time import. Never parse an operator's key file as shell code."""

import argparse
import asyncio
import json
import os
import re
import stat
import subprocess
import sys


def parse_keys(lines, prefix="NOLIM"):
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", prefix):
        raise ValueError("Invalid import prefix")
    slots, seen = {}, set()
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(rf"{prefix}_API_KEY_([0-9]{{3,}})=([!-~]+)", line)
        if not match:
            raise ValueError(f"Invalid entry at line {number}")
        suffix, key = match.groups()
        slot = "nolim-" + suffix
        if (len(suffix) > 3 and suffix.startswith("0")) or slot in slots or key in seen:
            raise ValueError(f"Duplicate or non-canonical entry at line {number}")
        if key.startswith(("os.environ/", "oidc/", "$", "'", '"')) or key == "***":
            raise ValueError(f"Expected a literal API key at line {number}")
        seen.add(key)
        slots[slot] = key
    if not slots:
        raise ValueError("Empty key file")
    return slots


def read_keys(path, prefix):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as f:
        meta = os.fstat(f.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077 or meta.st_uid != os.getuid():
            raise ValueError("Use an owner-only regular file (mode 0600)")
        try:
            return parse_keys(f, prefix)
        except UnicodeError:
            raise ValueError("Expected an ASCII key file") from None


async def apply_keys(client, slots):
    response = await client.get("/credentials")
    response.raise_for_status()
    existing = {item["credential_name"] for item in response.json()["credentials"]}
    created = 0
    for slot, key in slots.items():
        if slot in existing:
            continue
        response = await client.post("/credentials", json={
            "credential_name": slot,
            "credential_info": {"custom_llm_provider": "openai"},
            "credential_values": {"api_key": key},
        })
        response.raise_for_status()
        created += 1
    return created


async def receive():
    import httpx

    if os.environ.get("OPENAI_NOLIM_ENABLED", "").lower() != "true":
        raise ValueError("Provider disabled")
    slots = json.load(sys.stdin)
    if not slots or not all(re.fullmatch(r"nolim-[0-9]{3,}", slot) for slot in slots):
        raise ValueError("Invalid slots")
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:4000", trust_env=False, follow_redirects=False,
        headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]},
    ) as client:
        created = await apply_keys(client, slots)
    print(f"Created: {created}; existing slots left unchanged: {len(slots) - created}")


def main():
    if sys.argv[1:] == ["--receive"]:
        try:
            asyncio.run(receive())
        except Exception:
            sys.exit("Import stopped. Check LiteLLM readiness and existing slots in LLM Credentials.")
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("--prefix", default="NOLIM", help="Name before _API_KEY_ in a legacy file")
    args = parser.parse_args()
    try:
        slots = read_keys(args.file, args.prefix)
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    # Use the deployment context for the selected profile; only the container
    # needs the administrator key. Neither secrets nor file contents enter argv.
    result = subprocess.run([
        sys.executable, "scripts/deployment.py", "compose", "exec", "-T", "--index", "1",
        "litellm", "/app/.venv/bin/python", "-m", "litellm_guardrails.nolim_import", "--receive",
    ], input=json.dumps(slots).encode())
    sys.exit(result.returncode)


if __name__ == "__main__":
    main()
