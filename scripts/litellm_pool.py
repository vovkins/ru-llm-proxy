"""Verify LiteLLM routes before a drained production scale-down returns."""
from __future__ import annotations

import re
import subprocess
import time


# Both production gateways use Docker DNS (valid=1s) and the default
# upstream fail_timeout (10s). A failed peer may be temporarily invisible.
DNS_INTERVAL = 1.0
FAIL_TIMEOUT = 10.0


def _snapshot(rows, desired):
    def running(service):
        return [row for row in rows if row["State"]["Running"] and
                row["Config"]["Labels"].get("com.docker.compose.service") == service]

    nginx, replicas = running("nginx"), running("litellm")
    if len(nginx) != 1 or len(replicas) != desired:
        return None
    # The extended stack can resolve LiteLLM over either shared network.
    # Require all addresses in an answer to belong to one complete pool.
    pools = []
    for name in nginx[0]["NetworkSettings"]["Networks"]:
        peers = {row["NetworkSettings"]["Networks"].get(name, {}).get("IPAddress"): row["Id"]
                 for row in replicas}
        if len(peers) == desired and all(peers):
            pools.append(peers)
    return nginx[0]["Id"], pools


def _exec(nginx, deadline, *args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        run = subprocess.run(["docker", "exec", nginx, *args], capture_output=True,
                             text=True, errors="replace", timeout=min(5, remaining))
    except (OSError, subprocess.SubprocessError):
        return None
    return run if run.returncode == 0 else None


def _dns(nginx, deadline):
    result = _exec(nginx, deadline, "nslookup", "-type=A", "litellm", "127.0.0.11")
    # BusyBox includes the nameserver as 127.0.0.11:53. Ignore that line.
    return set(re.findall(r"^Address:[ \t]+([0-9.]+)$", result.stdout, re.M)) if result else set()


def _probe(nginx, deadline):
    result = _exec(nginx, deadline, "wget", "-Y", "off", "-S", "-T", "3", "-O", "/dev/null",
                   "http://127.0.0.1:4001/health/liveliness")
    if not result:
        return None
    statuses = re.findall(r"^\s*HTTP/\S+ (\d+)", result.stderr, re.M)
    peers = re.findall(r"^[ \t]*X-LiteLLM-Peer:[ \t]*(.+)$", result.stderr, re.I | re.M)
    if statuses != ["200"] or len(peers) != 1:
        return None
    match = re.fullmatch(r"([0-9.]+):4000", peers[0].strip())
    return match.group(1) if match else None


def _sample(containers, previous, desired, deadline):
    snapshot = _snapshot(containers(deadline), desired)
    if not snapshot:
        return None, "replicas"
    nginx, pools = snapshot
    dns = _dns(nginx, deadline)
    pool = next((p for p in pools if p.keys() == dns), None)
    if not pool:
        return None, "dns"

    seen = set()
    for _ in range(max(previous + 1, 2 * desired)):
        peer = _probe(nginx, deadline)
        if peer not in pool:
            return None, "route"
        seen.add(peer)
    if seen != dns:
        return None, "coverage"
    if _dns(nginx, deadline) != dns or _snapshot(containers(deadline), desired) != snapshot:
        return None, "changed"
    return (nginx, pool), "stability"


def wait_for_pool(containers, previous, desired, timeout):
    """Sample with traffic drained. Return the budget left for the final health check."""
    deadline = time.monotonic() + timeout
    last = None
    stable_since = None
    reason = "replicas"
    while time.monotonic() < deadline:
        try:
            current, reason = _sample(containers, previous, desired, deadline)
        except (OSError, subprocess.SubprocessError):
            current, reason = None, "inspect"
        now = time.monotonic()
        # A temporarily excluded peer may reappear after fail_timeout.
        # Require complete series across that window on the same live pool.
        if not current or current != last:
            stable_since = now
        elif now - stable_since > FAIL_TIMEOUT and now < deadline:
            return deadline - now
        last = current
        time.sleep(max(0, min(DNS_INTERVAL, deadline - now)))
    raise TimeoutError(reason)
