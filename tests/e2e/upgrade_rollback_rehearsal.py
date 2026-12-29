#!/usr/bin/env python3
"""Live Docker rehearsal of paired Analyzer+Triton upgrade and rollback (single-node and A+B).

Rehearses the maintenance-window operator procedure documented in docs/ner-triton.md
(traffic closed during transitions, persistent volumes preserved):
  1. Single-node:
     - old_release (main v1 / W=384, persistent Redis volume with marker)
     - mixed_old_triton_new_analyzer (old Triton + new PR Analyzer -> contract-mismatch fail-closed)
     - paired_upgrade (PR v2.5 / W=512 / dynamic=1, Redis volume preserved, W=512 seam check)
     - mixed_new_triton_old_analyzer (new PR Triton + old main Analyzer -> contract-mismatch fail-closed)
     - fixed_fallback (PR v2.5 / W=512 / dynamic=0 on same dynamic ONNX, distinct cache signature)
     - full_rollback (paired rollback to main v1 / W=384, Redis volume preserved, sig restored)
  2. Two-node A+B (primary node A with persistent Redis volume + compute node B, traffic closed):
     - ab_old_release (both nodes on main v1 / W=384, matching signatures)
     - ab_node_b_upgraded (Node B paired upgrade to PR v2.5, direct local probes only, no mixed pool)
     - ab_both_upgraded (Node A paired upgrade to PR v2.5, matching signatures before reopening traffic)
     - ab_both_fixed_fallback (both Node B and Node A switched to dynamic=0, matching signatures)
     - ab_full_rollback (Node B then Node A rolled back as pairs to main v1, matching signatures, Redis preserved)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/e2e")]

from dynamic_padding_checks import WINDOW_EDGE_NOTE  # noqa: E402
from ru_llm_logging.startup import startup_event  # noqa: E402
from ner_test_support import (  # noqa: E402
    check_internal_network,
    docker,
    identities,
    image_id,
    interruption,
    wait_ready,
    write_report,
)

SHORT_PROBE = "Клиент Олег Волков из ООО Север подписал договор OV-2026/81."
SHORT_VALUES = ("Олег Волков", "ООО Север", "OV-2026/81")
EDGE_VALUES = ("Марина Орлова", "OV-2026/77")


def _http_json(
    method: str, url: str, payload: dict | None = None, *, timeout: float = 30.0
) -> tuple[int, dict | str]:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, raw


def spans_cover_values(text: str, entities: list[dict], values: tuple[str, ...]) -> bool:
    for val in values:
        pos = text.find(val)
        if pos < 0:
            return False
        end = pos + len(val)
        covered: set[int] = set()
        for ent in entities:
            s, e = int(ent["start"]), int(ent["end"])
            if s < end and e > pos:
                covered.update(range(max(pos, s), min(end, e)))
        if len(covered) != len(val):
            return False
    return True


def _wait_triton_ready(triton: str, nginx: str, timeout: float = 180.0) -> None:
    def _ready() -> bool:
        r1 = subprocess.run(
            ["docker", "exec", triton, "python3", "/opt/ru-ner/verify_triton_service.py"],
            capture_output=True,
            timeout=10,
        )
        r2 = subprocess.run(
            [
                "docker", "exec", nginx, "wget", "-qO-", "-T", "5",
                "http://127.0.0.1:8000/v2/models/tiny2/versions/1/ready",
            ],
            capture_output=True,
            timeout=10,
        )
        return r1.returncode == 0 and r2.returncode == 0

    wait_ready(_ready, timeout)


def _wait_analyzer_ready(base_url: str, timeout: float = 180.0) -> dict:
    last_health: dict = {}

    def _ready() -> bool:
        nonlocal last_health
        try:
            status, body = _http_json("GET", f"{base_url}/api/v1/health", timeout=5.0)
            if status == 200 and isinstance(body, dict) and body.get("ner_state") == "ready":
                last_health = body
                return True
        except Exception:
            return False
        return False

    wait_ready(_ready, timeout)
    return last_health


def _container_state(container: str) -> tuple[str, int | None]:
    proc = subprocess.run(
        ["docker", "inspect", container, "--format", "{{.State.Status}}\t{{.State.ExitCode}}"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if proc.returncode != 0:
        return "missing", None
    parts = proc.stdout.strip().split("\t")
    status = parts[0] if parts else "unknown"
    code = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else None
    return status, code


STARTUP_REFUSAL_MARKERS = (
    "presidio_ner_startup_failed",
    "Refusing to start Presidio Analyzer",
    "NERConfigurationError",
)
TRITON_CONTRACT_REASON_MARKERS = (
    "Triton identity does not match the trusted artifact",
    "Triton tensor contract is invalid",
    "Triton configuration must contain identity parameters",
)
CONTRACT_HTTP_FAILURE_CLASSES = frozenset({
    "triton_contract_invalid",
})


def _container_logs(container: str) -> str:
    proc = subprocess.run(
        ["docker", "logs", container],
        capture_output=True,
        text=True,
        timeout=15,
    )
    return (proc.stdout or "") + "\n" + (proc.stderr or "")


def _probe_triton_contract_rejection(
    network: str,
    analyzer_image_id: str,
    *,
    dynamic_padding: bool,
) -> dict:
    """Invoke TritonModel contract check directly from analyzer_image against live Triton on network."""
    probe_code = "\n".join([
        "import json",
        "from model_artifact import load_and_verify_runtime_artifact",
        "from ner.triton_model import TritonModel",
        "from ner.triton_recognizer import NERConfigurationError, TritonNERRecognizer",
        "rec = TritonNERRecognizer()",
        "manifest = load_and_verify_runtime_artifact(rec.model_directory)",
        "config = json.loads((rec.model_directory / 'config.json').read_text())",
        "try:",
        "    model = TritonModel(rec._backend_settings, manifest, config, dynamic_padding=rec._dynamic_padding)",
        "    model.close()",
        "    print(json.dumps({'error_type': None, 'message': 'unexpectedly_succeeded'}))",
        "except NERConfigurationError as exc:",
        "    print(json.dumps({'error_type': type(exc).__name__, 'message': str(exc)}))",
        "except Exception as exc:",
        "    print(json.dumps({'error_type': type(exc).__name__, 'message': str(exc)}))",
    ])
    proc = docker(
        "run", "--rm", "--network", network,
        "-e", f"PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING={'1' if dynamic_padding else '0'}",
        analyzer_image_id,
        "python", "-c", probe_code,
        capture_output=True,
        text=True,
        timeout=45,
    )
    lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
    if not lines:
        raise RuntimeError(f"Triton contract probe produced no output (stderr={proc.stderr!r})")
    return json.loads(lines[-1])


ALLOWED_MAIN_FAILURE_PHASES = frozenset({
    ("triton_loading", "triton_load_failed"),
    ("triton_readiness", "triton_contract_invalid"),
})
_PHASE_CLASS_RE = re.compile(r"\bphase=([a-z0-9_]+)\s+failure_class=([a-z0-9_]+)\b")


def _extract_startup_failure_phase(logs: str) -> tuple[str | None, str | None]:
    """Extract (phase, failure_class) from Analyzer's structured startup failure logs."""
    for line in logs.splitlines():
        if "presidio_ner_startup_failed" in line and "{" in line:
            start = line.find("{")
            try:
                parsed = json.loads(line[start:])
            except ValueError:
                parsed = None
            projected = startup_event(parsed)
            if projected and projected["event"] == "presidio_ner_startup_failed":
                phase = projected.get("phase")
                failure_class = projected.get("failure_class")
                if isinstance(phase, str) and isinstance(failure_class, str):
                    return phase, failure_class
    match = _PHASE_CLASS_RE.search(logs)
    if match:
        return match.group(1), match.group(2)
    return None, None


def verify_fail_closed_contract_error(
    mode: str,
    *,
    exit_code: int | None = None,
    logs: str = "",
    contract_probe: dict | None = None,
    health_body: dict | str | None = None,
) -> dict:
    """Confirm fail-closed rejection is specifically an Analyzer<->Triton contract mismatch."""
    if mode == "startup_abort":
        if exit_code in (None, 0):
            raise RuntimeError(f"Expected non-zero exit code for startup_abort, got {exit_code!r}")
        if exit_code == 137:
            raise RuntimeError("Analyzer exited with 137 (OOM/SIGKILL), not a contract mismatch error")
        if not any(marker in logs for marker in STARTUP_REFUSAL_MARKERS):
            raise RuntimeError(
                f"Analyzer exited with code {exit_code} without NER startup refusal marker"
            )
        main_phase, main_failure_class = _extract_startup_failure_phase(logs)
        if contract_probe is not None:
            if (main_phase, main_failure_class) not in ALLOWED_MAIN_FAILURE_PHASES:
                raise RuntimeError(
                    f"Main Analyzer failed in phase={main_phase!r}, failure_class={main_failure_class!r} "
                    f"instead of a Triton loading/contract stage {sorted(ALLOWED_MAIN_FAILURE_PHASES)}"
                )
            error_type = contract_probe.get("error_type")
            message = str(contract_probe.get("message") or "")
            if error_type != "NERConfigurationError":
                raise RuntimeError(
                    f"Triton contract probe returned {error_type!r} ({message!r}), "
                    "expected NERConfigurationError"
                )
            matched_reason = next(
                (marker for marker in TRITON_CONTRACT_REASON_MARKERS if marker in message),
                None,
            )
            if matched_reason is None:
                raise RuntimeError(
                    f"Analyzer raised NERConfigurationError for an unrelated reason ({message!r}) "
                    f"rather than an Analyzer/Triton contract mismatch; expected one of "
                    f"{TRITON_CONTRACT_REASON_MARKERS}"
                )
        else:
            if "NERConfigurationError" not in logs:
                raise RuntimeError(
                    f"Analyzer exited with code {exit_code} without NERConfigurationError"
                )
            matched_reason = next(
                (marker for marker in TRITON_CONTRACT_REASON_MARKERS if marker in logs),
                None,
            )
            if matched_reason is None:
                raise RuntimeError(
                    f"Analyzer raised NERConfigurationError (exit {exit_code}) for an unrelated "
                    f"reason rather than an Analyzer/Triton contract mismatch; expected one of "
                    f"{TRITON_CONTRACT_REASON_MARKERS}"
                )
        result = {
            "mode": "startup_abort",
            "exit_code": exit_code,
            "contract_error_verified": True,
            "matched_error": f"NERConfigurationError: {matched_reason}",
        }
        if main_phase is not None:
            result["main_failure_phase"] = main_phase
            result["main_failure_class"] = main_failure_class
        return result
    if mode == "http_503":
        failure_class = (
            health_body.get("ner_failure_class")
            if isinstance(health_body, dict)
            else None
        )
        if failure_class not in CONTRACT_HTTP_FAILURE_CLASSES:
            raise RuntimeError(
                f"HTTP 503 health did not report a Triton contract mismatch failure class "
                f"{sorted(CONTRACT_HTTP_FAILURE_CLASSES)}: got {failure_class!r}"
            )
        return {
            "mode": "http_503",
            "contract_error_verified": True,
            "ner_failure_class": failure_class,
        }
    raise RuntimeError(f"Unsupported fail-closed mode: {mode!r}")


def _wait_analyzer_fail_closed(
    container: str,
    base_url: str,
    *,
    network: str,
    analyzer_image_id: str,
    dynamic_padding: bool,
    timeout: float = 90.0,
) -> dict:
    """Confirm mixed Analyzer+Triton pair fails closed with an explicit Triton contract-mismatch error."""
    outcome: dict = {}

    def _failed_closed() -> bool:
        nonlocal outcome
        state, exit_code = _container_state(container)
        if state == "exited" and exit_code not in (None, 0):
            logs = _container_logs(container)
            probe = _probe_triton_contract_rejection(
                network, analyzer_image_id, dynamic_padding=dynamic_padding
            )
            verified = verify_fail_closed_contract_error(
                "startup_abort",
                exit_code=exit_code,
                logs=logs,
                contract_probe=probe,
            )
            outcome = {"container_state": state, **verified}
            return True
        try:
            status, body = _http_json("GET", f"{base_url}/api/v1/health", timeout=5.0)
            if status == 503:
                a_status, _ = _http_json(
                    "POST",
                    f"{base_url}/api/v1/analyze",
                    {"text": SHORT_PROBE, "language": "ru", "score_threshold": 0.35},
                    timeout=15.0,
                )
                if a_status != 503:
                    raise RuntimeError(f"Mixed pair health was 503 but analyze returned {a_status}")
                verified = verify_fail_closed_contract_error("http_503", health_body=body)
                outcome = {
                    "health_status": status,
                    "analyze_status": a_status,
                    **verified,
                }
                return True
            if status == 200 and isinstance(body, dict) and body.get("ner_state") == "ready":
                raise RuntimeError(f"Mixed Analyzer+Triton pair unexpectedly became ready: {body!r}")
        except RuntimeError:
            raise
        except Exception:
            return False
        return False

    wait_ready(_failed_closed, timeout)
    return outcome


def _assert_analyze_ok(
    base_url: str, text: str, values: tuple[str, ...], *, label: str
) -> list[tuple[str, int, int]]:
    status, body = _http_json(
        "POST",
        f"{base_url}/api/v1/analyze",
        {"text": text, "language": "ru", "score_threshold": 0.35},
        timeout=60.0,
    )
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("entities"), list):
        raise RuntimeError(f"{label}: expected 200 analyze response, got {status}: {body!r}")
    entities = body["entities"]
    if not spans_cover_values(text, entities, values):
        raise RuntimeError(f"{label}: entities did not cover expected values {values}: {entities!r}")
    return sorted((str(e["entity_type"]), int(e["start"]), int(e["end"])) for e in entities)


def _start_triton(
    name: str, network: str, triton_image_id: str, *, instances: int = 1
) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
    docker(
        "run", "-d", "--name", name, "--network", network, "--network-alias", "ner-triton",
        "-e", f"TRITON_MODEL_INSTANCES={instances}",
        triton_image_id,
        stdout=subprocess.DEVNULL,
    )


def _start_analyzer(
    name: str,
    network: str,
    analyzer_image_id: str,
    *,
    port: int,
    dynamic_padding: bool,
) -> None:
    subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=30)
    docker(
        "run", "-d", "--name", name, "--network", "bridge",
        "-e", "PRESIDIO_ANALYZER_WORKERS=1",
        "-e", "PRESIDIO_ANALYZER_CONCURRENCY_LIMIT=2",
        "-e", "PRESIDIO_ANALYZER_QUEUE_LIMIT=16",
        "-e", "OMP_NUM_THREADS=1",
        "-e", "MKL_NUM_THREADS=1",
        "-e", f"PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING={'1' if dynamic_padding else '0'}",
        "-p", f"127.0.0.1:{port}:5001",
        analyzer_image_id,
        stdout=subprocess.DEVNULL,
    )
    docker("network", "connect", network, name, stdout=subprocess.DEVNULL)


def _redis_cmd(container: str, *args: str) -> str:
    proc = docker("exec", container, "redis-cli", *args, capture_output=True, text=True, timeout=15)
    return proc.stdout.strip()


def _verify_health_contract(
    health: dict,
    *,
    expected_sha: str,
    expected_dynamic: bool,
    label: str,
) -> str:
    if health.get("ner_onnx_sha256") != expected_sha:
        raise RuntimeError(
            f"{label}: expected ner_onnx_sha256={expected_sha}, got {health.get('ner_onnx_sha256')}"
        )
    actual_dyn = health.get("ner_dynamic_padding")
    if actual_dyn is not None and actual_dyn is not expected_dynamic:
        raise RuntimeError(
            f"{label}: expected ner_dynamic_padding={expected_dynamic!r}, got {actual_dyn!r}"
        )
    sig = health.get("analysis_signature")
    if not isinstance(sig, str) or len(sig) != 64:
        raise RuntimeError(f"{label}: missing valid analysis_signature")
    return sig


def run_single_node_rehearsal(
    *,
    main_analyzer_id: str,
    main_triton_id: str,
    main_identity: dict,
    pr_analyzer_id: str,
    pr_triton_id: str,
    pr_identity: dict,
    nginx_image: str,
    redis_image: str,
    port: int,
) -> dict:
    """Rehearse single-node upgrade, mismatch fail-closed, fixed fallback, and full rollback."""
    tag = uuid.uuid4().hex[:8]
    prefix = f"ru-ner-rehearsal-1n-{tag}"
    net = f"{prefix}-net"
    vol = f"{prefix}-redis-data"
    redis = f"{prefix}-redis"
    nginx = f"{prefix}-nginx"
    triton = f"{prefix}-triton"
    analyzer = f"{prefix}-analyzer"
    base_url = f"http://127.0.0.1:{port}"
    phases: dict[str, dict] = {}

    try:
        docker("network", "create", "--internal", net, stdout=subprocess.DEVNULL)
        check_internal_network(net)
        docker("volume", "create", vol, stdout=subprocess.DEVNULL)
        docker(
            "run", "-d", "--name", redis, "--network", net, "--network-alias", "redis",
            "-v", f"{vol}:/data",
            redis_image, "redis-server", "--appendonly", "yes",
            stdout=subprocess.DEVNULL,
        )
        wait_ready(lambda: _redis_cmd(redis, "PING") == "PONG", 30)
        _redis_cmd(redis, "SET", "rehearsal:single:marker", "preserved")

        docker(
            "run", "-d", "--name", nginx, "--network", net, "--network-alias", "nginx",
            "-v", f"{ROOT / 'nginx/conf.d/triton.conf'}:/etc/nginx/conf.d/triton.conf:ro",
            nginx_image, stdout=subprocess.DEVNULL,
        )

        # Phase 1: Old release (main v1 / W=384)
        _start_triton(triton, net, main_triton_id)
        _wait_triton_ready(triton, nginx)
        _start_analyzer(analyzer, net, main_analyzer_id, port=port, dynamic_padding=False)
        h_old = _wait_analyzer_ready(base_url)
        sig_old = _verify_health_contract(
            h_old, expected_sha=main_identity["onnx_sha256"], expected_dynamic=False, label="1n.old_release"
        )
        _assert_analyze_ok(base_url, SHORT_PROBE, SHORT_VALUES, label="1n.old_release")
        phases["old_release"] = {
            "status": "passed",
            "revision": main_identity["revision"],
            "onnx_sha256": main_identity["onnx_sha256"],
            "analysis_signature": sig_old,
            "redis_marker": _redis_cmd(redis, "GET", "rehearsal:single:marker"),
        }

        # Phase 2a: Incompatible mix (old main Triton + new PR Analyzer) must fail closed on contract mismatch
        _start_analyzer(analyzer, net, pr_analyzer_id, port=port, dynamic_padding=True)
        mix_old_t_new_a = _wait_analyzer_fail_closed(
            analyzer,
            base_url,
            network=net,
            analyzer_image_id=pr_analyzer_id,
            dynamic_padding=True,
        )
        phases["mixed_old_triton_new_analyzer"] = {"status": "passed", **mix_old_t_new_a}

        # Phase 3: Paired upgrade to PR v2.5 / W=512 / dynamic=1 (Redis volume untouched)
        _start_triton(triton, net, pr_triton_id)
        _wait_triton_ready(triton, nginx)
        _start_analyzer(analyzer, net, pr_analyzer_id, port=port, dynamic_padding=True)
        h_new = _wait_analyzer_ready(base_url)
        sig_new_dyn = _verify_health_contract(
            h_new, expected_sha=pr_identity["onnx_sha256"], expected_dynamic=True, label="1n.paired_upgrade"
        )
        if sig_new_dyn == sig_old:
            raise RuntimeError("1n.paired_upgrade: analysis_signature did not change after model upgrade")
        spans_dyn_short = _assert_analyze_ok(base_url, SHORT_PROBE, SHORT_VALUES, label="1n.paired_upgrade.short")
        spans_dyn_edge = _assert_analyze_ok(base_url, WINDOW_EDGE_NOTE, EDGE_VALUES, label="1n.paired_upgrade.edge")
        marker_after_upgrade = _redis_cmd(redis, "GET", "rehearsal:single:marker")
        if marker_after_upgrade != "preserved":
            raise RuntimeError(f"1n.paired_upgrade: Redis volume marker lost: {marker_after_upgrade!r}")
        phases["paired_upgrade"] = {
            "status": "passed",
            "revision": pr_identity["revision"],
            "onnx_sha256": pr_identity["onnx_sha256"],
            "analysis_signature": sig_new_dyn,
            "window_edge_ok": True,
            "redis_marker": marker_after_upgrade,
        }

        # Phase 3b: Incompatible mix (new PR Triton + old main Analyzer) must fail closed on contract mismatch
        _start_analyzer(analyzer, net, main_analyzer_id, port=port, dynamic_padding=False)
        mix_new_t_old_a = _wait_analyzer_fail_closed(
            analyzer,
            base_url,
            network=net,
            analyzer_image_id=main_analyzer_id,
            dynamic_padding=False,
        )
        phases["mixed_new_triton_old_analyzer"] = {"status": "passed", **mix_new_t_old_a}

        # Phase 4: Padding fallback (DYNAMIC_PADDING=0 on same PR v2.5 ONNX; NOT model rollback)
        _start_analyzer(analyzer, net, pr_analyzer_id, port=port, dynamic_padding=False)
        h_fb = _wait_analyzer_ready(base_url)
        sig_new_fb = _verify_health_contract(
            h_fb, expected_sha=pr_identity["onnx_sha256"], expected_dynamic=False, label="1n.fixed_fallback"
        )
        if sig_new_fb in {sig_old, sig_new_dyn}:
            raise RuntimeError("1n.fixed_fallback: analysis_signature must be distinct from old and dynamic")
        spans_fb_short = _assert_analyze_ok(base_url, SHORT_PROBE, SHORT_VALUES, label="1n.fixed_fallback.short")
        spans_fb_edge = _assert_analyze_ok(base_url, WINDOW_EDGE_NOTE, EDGE_VALUES, label="1n.fixed_fallback.edge")
        if spans_fb_short != spans_dyn_short or spans_fb_edge != spans_dyn_edge:
            raise RuntimeError("1n.fixed_fallback: entity parity mismatch vs dynamic mode")
        phases["fixed_fallback"] = {
            "status": "passed",
            "onnx_sha256": pr_identity["onnx_sha256"],
            "analysis_signature": sig_new_fb,
            "parity_vs_dynamic": True,
        }

        # Phase 5: Full paired rollback back to main v1 / W=384 (Redis volume untouched)
        _start_triton(triton, net, main_triton_id)
        _wait_triton_ready(triton, nginx)
        _start_analyzer(analyzer, net, main_analyzer_id, port=port, dynamic_padding=False)
        h_rb = _wait_analyzer_ready(base_url)
        sig_rb = _verify_health_contract(
            h_rb, expected_sha=main_identity["onnx_sha256"], expected_dynamic=False, label="1n.full_rollback"
        )
        if sig_rb != sig_old:
            raise RuntimeError(f"1n.full_rollback: expected restored sig {sig_old}, got {sig_rb}")
        _assert_analyze_ok(base_url, SHORT_PROBE, SHORT_VALUES, label="1n.full_rollback")
        marker_after_rb = _redis_cmd(redis, "GET", "rehearsal:single:marker")
        if marker_after_rb != "preserved":
            raise RuntimeError(f"1n.full_rollback: Redis volume marker lost: {marker_after_rb!r}")
        phases["full_rollback"] = {
            "status": "passed",
            "revision": main_identity["revision"],
            "onnx_sha256": main_identity["onnx_sha256"],
            "analysis_signature": sig_rb,
            "signature_matches_old": True,
            "redis_marker": marker_after_rb,
        }
        return {"topology": "single_node", "status": "passed", "phases": phases}
    finally:
        subprocess.run(["docker", "rm", "-f", analyzer, triton, nginx, redis], capture_output=True, timeout=30)
        subprocess.run(["docker", "network", "rm", net], capture_output=True, timeout=30)
        subprocess.run(["docker", "volume", "rm", vol], capture_output=True, timeout=30)


def run_ab_rehearsal(
    *,
    main_analyzer_id: str,
    main_triton_id: str,
    main_identity: dict,
    pr_analyzer_id: str,
    pr_triton_id: str,
    pr_identity: dict,
    nginx_image: str,
    redis_image: str,
    port_a: int,
    port_b: int,
) -> dict:
    """Rehearse two-node A+B paired upgrade (Node B first, then Node A) and paired rollback."""
    tag = uuid.uuid4().hex[:8]
    prefix = f"ru-ner-rehearsal-ab-{tag}"
    net_a = f"{prefix}-net-a"
    net_b = f"{prefix}-net-b"
    vol_a = f"{prefix}-redis-a"
    redis_a = f"{prefix}-redis-a"
    nginx_a, triton_a, analyzer_a = f"{prefix}-nginx-a", f"{prefix}-triton-a", f"{prefix}-analyzer-a"
    nginx_b, triton_b, analyzer_b = f"{prefix}-nginx-b", f"{prefix}-triton-b", f"{prefix}-analyzer-b"
    url_a = f"http://127.0.0.1:{port_a}"
    url_b = f"http://127.0.0.1:{port_b}"
    phases: dict[str, dict] = {}

    try:
        for net in (net_a, net_b):
            docker("network", "create", "--internal", net, stdout=subprocess.DEVNULL)
            check_internal_network(net)
        docker("volume", "create", vol_a, stdout=subprocess.DEVNULL)
        docker(
            "run", "-d", "--name", redis_a, "--network", net_a, "--network-alias", "redis",
            "-v", f"{vol_a}:/data",
            redis_image, "redis-server", "--appendonly", "yes",
            stdout=subprocess.DEVNULL,
        )
        wait_ready(lambda: _redis_cmd(redis_a, "PING") == "PONG", 30)
        _redis_cmd(redis_a, "SET", "rehearsal:ab:marker", "preserved")

        for nx, net in ((nginx_a, net_a), (nginx_b, net_b)):
            docker(
                "run", "-d", "--name", nx, "--network", net, "--network-alias", "nginx",
                "-v", f"{ROOT / 'nginx/conf.d/triton.conf'}:/etc/nginx/conf.d/triton.conf:ro",
                nginx_image, stdout=subprocess.DEVNULL,
            )

        # Phase 1: Both Node A and Node B on old main v1 / W=384
        _start_triton(triton_a, net_a, main_triton_id)
        _start_triton(triton_b, net_b, main_triton_id)
        _wait_triton_ready(triton_a, nginx_a)
        _wait_triton_ready(triton_b, nginx_b)
        _start_analyzer(analyzer_a, net_a, main_analyzer_id, port=port_a, dynamic_padding=False)
        _start_analyzer(analyzer_b, net_b, main_analyzer_id, port=port_b, dynamic_padding=False)
        sig_a_old = _verify_health_contract(
            _wait_analyzer_ready(url_a), expected_sha=main_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.old.A",
        )
        sig_b_old = _verify_health_contract(
            _wait_analyzer_ready(url_b), expected_sha=main_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.old.B",
        )
        if sig_a_old != sig_b_old:
            raise RuntimeError("ab.old: Node A and Node B signatures diverged on same main release")
        _assert_analyze_ok(url_a, SHORT_PROBE, SHORT_VALUES, label="ab.old.A")
        _assert_analyze_ok(url_b, SHORT_PROBE, SHORT_VALUES, label="ab.old.B")
        phases["ab_old_release"] = {"status": "passed", "node_a_sig": sig_a_old, "node_b_sig": sig_b_old}

        # Phase 2: Traffic closed on A; upgrade compute Node B as a pair (direct local probes only, no mixed pool)
        _start_triton(triton_b, net_b, pr_triton_id)
        _wait_triton_ready(triton_b, nginx_b)
        _start_analyzer(analyzer_b, net_b, pr_analyzer_id, port=port_b, dynamic_padding=True)
        sig_b_new = _verify_health_contract(
            _wait_analyzer_ready(url_b), expected_sha=pr_identity["onnx_sha256"],
            expected_dynamic=True, label="ab.node_b_upgraded.B",
        )
        sig_a_still_old = _verify_health_contract(
            _wait_analyzer_ready(url_a), expected_sha=main_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.node_b_upgraded.A",
        )
        if sig_b_new == sig_a_still_old:
            raise RuntimeError("ab.node_b_upgraded: Node B signature must differ from old Node A")
        _assert_analyze_ok(url_a, SHORT_PROBE, SHORT_VALUES, label="ab.node_b_upgraded.A")
        _assert_analyze_ok(url_b, WINDOW_EDGE_NOTE, EDGE_VALUES, label="ab.node_b_upgraded.B")
        phases["ab_node_b_upgraded"] = {
            "status": "passed",
            "node_a_sig": sig_a_still_old,
            "node_b_sig": sig_b_new,
            "signatures_distinct": True,
            "direct_probes_only": True,
        }

        # Phase 3: Upgrade primary Node A as a pair (preserving Redis volume); verify matching signatures before traffic
        _start_triton(triton_a, net_a, pr_triton_id)
        _wait_triton_ready(triton_a, nginx_a)
        _start_analyzer(analyzer_a, net_a, pr_analyzer_id, port=port_a, dynamic_padding=True)
        sig_a_new = _verify_health_contract(
            _wait_analyzer_ready(url_a), expected_sha=pr_identity["onnx_sha256"],
            expected_dynamic=True, label="ab.both_upgraded.A",
        )
        if sig_a_new != sig_b_new:
            raise RuntimeError("ab.both_upgraded: Node A and Node B signatures diverged on PR release")
        _assert_analyze_ok(url_a, WINDOW_EDGE_NOTE, EDGE_VALUES, label="ab.both_upgraded.A")
        _assert_analyze_ok(url_b, WINDOW_EDGE_NOTE, EDGE_VALUES, label="ab.both_upgraded.B")
        marker_up = _redis_cmd(redis_a, "GET", "rehearsal:ab:marker")
        if marker_up != "preserved":
            raise RuntimeError(f"ab.both_upgraded: Node A Redis marker lost: {marker_up!r}")
        phases["ab_both_upgraded"] = {
            "status": "passed",
            "node_a_sig": sig_a_new,
            "node_b_sig": sig_b_new,
            "signatures_match_before_traffic": True,
            "redis_marker": marker_up,
        }

        # Phase 4: Padding fallback on BOTH nodes (DYNAMIC_PADDING=0, same PR v2.5 ONNX); verify matching signatures
        _start_analyzer(analyzer_b, net_b, pr_analyzer_id, port=port_b, dynamic_padding=False)
        sig_b_fb = _verify_health_contract(
            _wait_analyzer_ready(url_b), expected_sha=pr_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.both_fallback.B",
        )
        _start_analyzer(analyzer_a, net_a, pr_analyzer_id, port=port_a, dynamic_padding=False)
        sig_a_fb = _verify_health_contract(
            _wait_analyzer_ready(url_a), expected_sha=pr_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.both_fallback.A",
        )
        if sig_a_fb != sig_b_fb:
            raise RuntimeError("ab.both_fallback: Node A and Node B signatures diverged on fixed fallback")
        if sig_a_fb in {sig_a_old, sig_a_new}:
            raise RuntimeError("ab.both_fallback: fallback signature must be distinct from old and dynamic")
        _assert_analyze_ok(url_a, WINDOW_EDGE_NOTE, EDGE_VALUES, label="ab.both_fallback.A")
        _assert_analyze_ok(url_b, WINDOW_EDGE_NOTE, EDGE_VALUES, label="ab.both_fallback.B")
        marker_fb = _redis_cmd(redis_a, "GET", "rehearsal:ab:marker")
        if marker_fb != "preserved":
            raise RuntimeError(f"ab.both_fallback: Node A Redis marker lost: {marker_fb!r}")
        phases["ab_both_fixed_fallback"] = {
            "status": "passed",
            "node_a_sig": sig_a_fb,
            "node_b_sig": sig_b_fb,
            "signatures_match_before_traffic": True,
            "redis_marker": marker_fb,
        }

        # Phase 5: Full paired rollback (Node B first, then Node A; Node A Redis volume untouched); verify matching signatures
        _start_triton(triton_b, net_b, main_triton_id)
        _wait_triton_ready(triton_b, nginx_b)
        _start_analyzer(analyzer_b, net_b, main_analyzer_id, port=port_b, dynamic_padding=False)
        sig_b_rb = _verify_health_contract(
            _wait_analyzer_ready(url_b), expected_sha=main_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.rollback.B",
        )
        _start_triton(triton_a, net_a, main_triton_id)
        _wait_triton_ready(triton_a, nginx_a)
        _start_analyzer(analyzer_a, net_a, main_analyzer_id, port=port_a, dynamic_padding=False)
        sig_a_rb = _verify_health_contract(
            _wait_analyzer_ready(url_a), expected_sha=main_identity["onnx_sha256"],
            expected_dynamic=False, label="ab.rollback.A",
        )
        if sig_a_rb != sig_b_rb:
            raise RuntimeError("ab.rollback: Node A and Node B signatures diverged after full rollback")
        if sig_a_rb != sig_a_old or sig_b_rb != sig_b_old:
            raise RuntimeError("ab.rollback: restored signatures did not match old release")
        _assert_analyze_ok(url_a, SHORT_PROBE, SHORT_VALUES, label="ab.rollback.A")
        _assert_analyze_ok(url_b, SHORT_PROBE, SHORT_VALUES, label="ab.rollback.B")
        marker_rb = _redis_cmd(redis_a, "GET", "rehearsal:ab:marker")
        if marker_rb != "preserved":
            raise RuntimeError(f"ab.rollback: Node A Redis marker lost: {marker_rb!r}")
        phases["ab_full_rollback"] = {
            "status": "passed",
            "node_a_sig": sig_a_rb,
            "node_b_sig": sig_b_rb,
            "signatures_match_before_traffic": True,
            "signature_matches_old": True,
            "redis_marker": marker_rb,
        }
        return {"topology": "ab_two_node", "status": "passed", "phases": phases}
    finally:
        subprocess.run(
            ["docker", "rm", "-f", analyzer_a, triton_a, nginx_a, redis_a, analyzer_b, triton_b, nginx_b],
            capture_output=True,
            timeout=30,
        )
        subprocess.run(["docker", "network", "rm", net_a, net_b], capture_output=True, timeout=30)
        subprocess.run(["docker", "volume", "rm", vol_a], capture_output=True, timeout=30)


def render_markdown(report: dict) -> str:
    lines = [
        "## Репетиция обновления и отката (1 узел и A+B)",
        "",
        f"- **Старый комплект (`main`):** ревизия `{report['main_identity']['revision'][:12]}` · ONNX `{report['main_identity']['onnx_sha256'][:12]}`",
        f"- **Новый комплект (PR #158):** ревизия `{report['pr_identity']['revision'][:12]}` · ONNX `{report['pr_identity']['onnx_sha256'][:12]}`",
        f"- **Итог:** `{report['status']}`",
        "",
        "| Топология | Этап | Статус | Детали |",
        "|---|---|---|---|",
    ]
    for section in (report["single_node"], report["ab_two_node"]):
        topo = section["topology"]
        for phase, info in section["phases"].items():
            details = ", ".join(
                f"{k}={v[:12] if isinstance(v, str) and len(v) == 64 else v}"
                for k, v in info.items()
                if k != "status"
            )
            lines.append(f"| `{topo}` | `{phase}` | `{info['status']}` | {details} |")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-analyzer-image", required=True)
    parser.add_argument("--main-triton-image", required=True)
    parser.add_argument("--main-contract-root", type=Path, required=True)
    parser.add_argument("--pr-analyzer-image", required=True)
    parser.add_argument("--pr-triton-image", required=True)
    parser.add_argument("--nginx-image", default="nginx:1.27-alpine")
    parser.add_argument("--redis-image", default="redis:7-alpine")
    parser.add_argument("--port-single", type=int, default=15201)
    parser.add_argument("--port-a", type=int, default=15211)
    parser.add_argument("--port-b", type=int, default=15212)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interruption)

    main_a_id = image_id(args.main_analyzer_image)
    main_t_id = image_id(args.main_triton_image)
    pr_a_id = image_id(args.pr_analyzer_image)
    pr_t_id = image_id(args.pr_triton_image)

    main_id = identities(
        {"presidio-analyzer": main_a_id, "ner-triton": main_t_id},
        contract_root=args.main_contract_root,
    )
    pr_id = identities({"presidio-analyzer": pr_a_id, "ner-triton": pr_t_id}, contract_root=ROOT)
    if main_id["revision"] == pr_id["revision"]:
        raise RuntimeError(f"Upgrade rehearsal requires distinct revisions, both are {main_id['revision']}")

    single = run_single_node_rehearsal(
        main_analyzer_id=main_a_id,
        main_triton_id=main_t_id,
        main_identity=main_id,
        pr_analyzer_id=pr_a_id,
        pr_triton_id=pr_t_id,
        pr_identity=pr_id,
        nginx_image=args.nginx_image,
        redis_image=args.redis_image,
        port=args.port_single,
    )
    ab = run_ab_rehearsal(
        main_analyzer_id=main_a_id,
        main_triton_id=main_t_id,
        main_identity=main_id,
        pr_analyzer_id=pr_a_id,
        pr_triton_id=pr_t_id,
        pr_identity=pr_id,
        nginx_image=args.nginx_image,
        redis_image=args.redis_image,
        port_a=args.port_a,
        port_b=args.port_b,
    )
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "status": "passed",
        "main_identity": main_id,
        "pr_identity": pr_id,
        "single_node": single,
        "ab_two_node": ab,
    }
    write_report(args.report, report)
    md = render_markdown(report)
    print("\n" + md, flush=True)
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(md + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
