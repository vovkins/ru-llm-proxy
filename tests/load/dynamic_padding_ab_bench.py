#!/usr/bin/env python3
"""Paired 3-mode CPU benchmark: main fixed vs PR dynamic vs PR fixed fallback.

Runs all three variants sequentially on the SAME host with identical model weights,
container limits, warmup, and deterministic request schedules across short, mixed,
and long profiles in interleaved series (A->B->C, C->B->A) to surface drift.

Reports per profile and variant:
- p50 / p95 / p99 latency (ms)
- throughput (successful req/s)
- share of correct 200 responses under 60 s
- 503 failure class breakdown
- average Triton batch size (delta nv_inference_count / delta nv_inference_exec_count)
- peak container memory (Analyzer, Triton, total MiB)
- cross-variant entity parity on deterministic probe texts
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import random
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests/load"), str(ROOT / "tests/e2e")]

from load_support import percentile  # noqa: E402
from ner_test_support import (  # noqa: E402
    check_internal_network,
    docker,
    identities,
    image_id,
    interruption,
    offline_probe,
    wait_ready,
    write_report,
)
from presidio.model_contract import SEQUENCE_LENGTH  # noqa: E402


@dataclass(frozen=True)
class VariantSpec:
    name: str
    analyzer_tag: str
    triton_tag: str
    dynamic_padding: bool
    expected_triton_dim: int
    expected_revision: str | None = None
    contract_root: Path | None = None


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    concurrency: int
    requests: int
    kind: str  # "short" | "mixed" | "long" | "xlarge"
    timeout_seconds: float = 90.0


DEFAULT_PROFILES: tuple[ProfileSpec, ...] = (
    ProfileSpec(name="short_c1", concurrency=1, requests=48, kind="short"),
    ProfileSpec(name="short_c8", concurrency=8, requests=96, kind="short"),
    ProfileSpec(name="mixed_c8", concurrency=8, requests=96, kind="mixed"),
    ProfileSpec(name="long_c8", concurrency=8, requests=32, kind="long"),
)
XLARGE_PROFILE = ProfileSpec(
    name="xlarge_c1", concurrency=1, requests=6, kind="xlarge", timeout_seconds=240.0
)

BENCH_NAMES = (
    "Олег Волков",
    "Анна Соколова",
    "Дмитрий Орлов",
    "Ольга Смирнова",
    "Сергей Морозов",
    "Мария Кузнецова",
)
BENCH_ORGS = (
    "ООО «Север»",
    "ООО «Вектор»",
    "ООО «Горизонт»",
    "ООО «Контур»",
)
EXPECTED_ID_RE = re.compile(r"(?:OV-\d+/\d+|AB-\d+|user\.\d+)")
TRITON_METRIC_RE = re.compile(
    r'^(nv_inference_(?:count|exec_count))\{[^}]*model="tiny2"[^}]*\}\s+([0-9eE.+_-]+)$'
)


def expected_values_for_text(text: str) -> tuple[str, ...]:
    """Return protected values (PERSON, ORGANIZATION, contract/login) in a benchmark prompt."""
    values = [name for name in BENCH_NAMES if name in text]
    values.extend(org for org in BENCH_ORGS if org in text)
    values.extend(EXPECTED_ID_RE.findall(text))
    return tuple(dict.fromkeys(values))


def spans_cover_values(text: str, spans: list[tuple[str, int, int]], values: tuple[str, ...]) -> bool:
    if any(not (0 <= s < e <= len(text)) for _, s, e in spans):
        return False
    for val in values:
        idx = text.find(val)
        if idx < 0:
            return False
        end = idx + len(val)
        covered: set[int] = set()
        for _, s, e in spans:
            if s < end and e > idx:
                covered.update(range(max(idx, s), min(end, e)))
        if len(covered) != len(val):
            return False
    return True


def parse_503_failure_class(detail: object, status_code: int) -> str:
    """Extract the most specific 503 failure class without losing nested failure_class/reason."""
    if isinstance(detail, dict):
        failure_class = detail.get("failure_class")
        code = detail.get("code")
        reason = detail.get("reason")
        error_type = detail.get("error_type")
        if failure_class:
            return (
                f"{code}:{failure_class}"
                if code and str(code) != str(failure_class)
                else str(failure_class)
            )
        if code and reason:
            return f"{code}:{reason}"
        if code:
            return str(code)
        if error_type:
            return str(error_type)
    return f"http_{status_code}"


def verify_variant_runtime(
    spec: VariantSpec,
    *,
    identity: dict,
    triton_input_dims: list[list[int]],
    health_info: dict,
) -> None:
    """Fail fast before measurement if Triton geometry or Analyzer padding flag mismatches."""
    expected_dims = [[spec.expected_triton_dim]] * 3
    if triton_input_dims != expected_dims:
        raise RuntimeError(
            f"{spec.name}: expected Triton input dims {expected_dims}, got {triton_input_dims}"
        )
    if spec.expected_revision is not None and identity.get("revision") != spec.expected_revision:
        raise RuntimeError(
            f"{spec.name}: expected model revision {spec.expected_revision!r}, got {identity.get('revision')!r}"
        )
    if health_info.get("ner_onnx_sha256") != identity.get("onnx_sha256"):
        raise RuntimeError(f"{spec.name}: Analyzer health onnx_sha256 differs from built artifact")
    actual_flag = health_info.get("ner_dynamic_padding")
    if (actual_flag is not None or spec.name != "main_fixed") and actual_flag is not spec.dynamic_padding:
        raise RuntimeError(
            f"{spec.name}: expected health ner_dynamic_padding={spec.dynamic_padding!r}, got {actual_flag!r}"
        )
    sig = health_info.get("analysis_signature")
    if not isinstance(sig, str) or len(sig) != 64:
        raise RuntimeError(f"{spec.name}: missing valid analysis_signature in Analyzer health")


def compute_profile_peak_memory(
    snapshots: list[tuple[float, float]],
) -> dict[str, float | None]:
    """Compute per-profile peaks strictly from simultaneous (analyzer, triton) snapshots."""
    if not snapshots:
        return {"analyzer": None, "triton": None, "total": None}
    peak_a = round(max(a for a, _ in snapshots), 2)
    peak_t = round(max(t for _, t in snapshots), 2)
    peak_joint = round(max(a + t for a, t in snapshots), 2)
    return {"analyzer": peak_a, "triton": peak_t, "total": peak_joint}


def build_profile_texts(kind: str, count: int, *, seed: int = 20261210) -> list[str]:
    """Build deterministic realistic Russian inputs per profile (no secrets)."""
    rng = random.Random(seed)
    names = BENCH_NAMES
    orgs = BENCH_ORGS

    def _short(idx: int) -> str:
        person = names[idx % len(names)]
        org = orgs[idx % len(orgs)]
        return f"Запрос #{idx}: клиент {person}, {org}, договор OV-{2026 + (idx % 5)}/{10 + (idx % 89)}."

    def _medium(idx: int, repeats: int) -> str:
        person = names[idx % len(names)]
        org = orgs[idx % len(orgs)]
        filler = (
            f"Служебное описание этапа обработки заявки {idx} без чувствительных параметров. "
            * repeats
        )
        return f"Заявка от {org}: {filler}Ответственный: {person}, логин=user.{idx}."

    def _long(idx: int) -> str:
        person = names[idx % len(names)]
        approver = names[(idx + 1) % len(names)]
        org = orgs[idx % len(orgs)]
        body = (
            f"Запись журнала проверки сетевой конфигурации #{idx % 17} без персональных данных. "
            * 82
        )
        return f"Инициатор: {person}, {org}. {body}Согласующий: {approver}, договор AB-{1000 + idx}."

    if kind == "short":
        return [_short(i) for i in range(count)]
    if kind == "long":
        return [_long(i) for i in range(count)]
    if kind == "xlarge":
        out = []
        for idx in range(count):
            person = names[idx % len(names)]
            approver = names[(idx + 1) % len(names)]
            org = orgs[idx % len(orgs)]
            body = (
                f"Запись журнала проверки сетевой конфигурации #{idx % 17} без персональных данных. "
                * 480
            )
            out.append(
                f"Инициатор: {person}, {org}. {body}Согласующий: {approver}, договор AB-{2000 + idx}."
            )
        return out
    if kind == "mixed":
        # Interleaved 20-item cycle: 50% short (bkt 32), 35% medium (bkts 64/128/256),
        # 15% long (multi-window, full SEQUENCE_LENGTH). The first 5 slots cover short,
        # medium, and multi-window long inputs so even small warmup/parity slices exercise them.
        cycle = (
            "short", "med2", "med7", "med14", "long",
            "short", "short", "med2", "short", "long",
            "short", "med7", "short", "med14", "short",
            "med2", "short", "short", "short", "long",
        )
        buckets = []
        for i in range(count):
            slot = cycle[i % len(cycle)]
            if slot == "short":
                buckets.append(_short(i))
            elif slot == "med2":
                buckets.append(_medium(i, 2))
            elif slot == "med7":
                buckets.append(_medium(i, 7))
            elif slot == "med14":
                buckets.append(_medium(i, 14))
            else:
                buckets.append(_long(i))
        rng.shuffle(buckets)
        return buckets
    raise ValueError(f"Unknown profile kind: {kind}")


PROFILE_TOKEN_SAMPLE_SIZES: dict[str, int] = {
    "short": 4,
    "mixed": 20,
    "long": 2,
    "xlarge": 1,
}


def measure_profile_token_counts(
    tokenizer,
    *,
    profile_kinds: tuple[str, ...] = ("short", "mixed", "long", "xlarge"),
) -> dict[str, dict[str, int]]:
    """Return min/max tokenized lengths for representative prompts of each benchmark profile."""
    def _len(text: str) -> int:
        encoded = tokenizer(text)
        ids = encoded["input_ids"] if isinstance(encoded, dict) else encoded.ids
        return len(ids)

    summary: dict[str, dict[str, int]] = {}
    for kind in profile_kinds:
        sample_n = PROFILE_TOKEN_SAMPLE_SIZES[kind]
        lengths = [_len(text) for text in build_profile_texts(kind, sample_n, seed=101)]
        summary[kind] = {"min_tokens": min(lengths), "max_tokens": max(lengths)}
    return summary


def measure_profile_token_counts_in_image(
    analyzer_image: str,
    *,
    profile_kinds: tuple[str, ...] = ("short", "mixed", "long", "xlarge"),
) -> dict[str, dict[str, int]]:
    """Measure benchmark profile prompt token lengths using the pinned tokenizer inside analyzer_image."""
    samples = {
        kind: build_profile_texts(kind, PROFILE_TOKEN_SAMPLE_SIZES[kind], seed=101)
        for kind in profile_kinds
    }
    probe_code = "\n".join([
        "import json, sys",
        "from ner.tokenization import ContentTokenizer",
        "from ner.text_processing import normalize_for_ner",
        "from ner.triton_recognizer import TritonNERRecognizer",
        "samples = json.loads(sys.argv[1])",
        "tok = ContentTokenizer(TritonNERRecognizer().model_directory)",
        "out = {}",
        "for kind, texts in samples.items():",
        "    lengths = [len(tok(normalize_for_ner(t).text)['input_ids']) for t in texts]",
        "    out[kind] = {'min_tokens': min(lengths), 'max_tokens': max(lengths)}",
        "print(json.dumps(out, sort_keys=True))",
    ])
    payload = json.dumps(samples, ensure_ascii=False)
    result = offline_probe(analyzer_image, "python", "-c", probe_code, payload)
    counts = json.loads(result.stdout.strip().splitlines()[-1])
    if not isinstance(counts, dict) or set(counts) != set(profile_kinds):
        raise RuntimeError(f"Invalid benchmark profile token counts: {counts!r}")
    for kind, item in counts.items():
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("min_tokens"), int)
            or not isinstance(item.get("max_tokens"), int)
            or item["min_tokens"] <= 0
            or item["max_tokens"] < item["min_tokens"]
        ):
            raise RuntimeError(f"Invalid token count bounds for profile {kind}: {item!r}")
    return counts


def parse_triton_batch_counters(metrics_text: str) -> tuple[float, float]:
    """Parse (nv_inference_count, nv_inference_exec_count) for tiny2 from Prometheus text."""
    infer_count = 0.0
    exec_count = 0.0
    for raw_line in metrics_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = TRITON_METRIC_RE.match(line)
        if not match:
            continue
        name, val_str = match.group(1), match.group(2)
        value = float(val_str)
        if name == "nv_inference_count":
            infer_count += value
        elif name == "nv_inference_exec_count":
            exec_count += value
    return infer_count, exec_count


def compute_avg_triton_batch(
    before: tuple[float, float], after: tuple[float, float]
) -> float | None:
    d_infer = after[0] - before[0]
    d_exec = after[1] - before[1]
    if d_exec <= 0:
        return None
    return round(d_infer / d_exec, 3)


def _parse_docker_mem_to_mib(mem_usage_field: str) -> float | None:
    part = mem_usage_field.split("/", 1)[0].strip()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B)", part)
    if not match:
        return None
    value = float(match.group(1))
    unit = match.group(2)
    scale = {
        "B": 1.0 / (1024 * 1024),
        "KB": 1000.0 / (1024 * 1024),
        "KiB": 1.0 / 1024.0,
        "MB": 1_000_000.0 / (1024 * 1024),
        "MiB": 1.0,
        "GB": 1_000_000_000.0 / (1024 * 1024),
        "GiB": 1024.0,
        "TB": 1e12 / (1024 * 1024),
        "TiB": 1024.0 * 1024.0,
    }.get(unit)
    return round(value * scale, 2) if scale is not None else None


def _read_cgroup_peak_mib(container_name: str) -> float | None:
    for path in ("/sys/fs/cgroup/memory.peak", "/sys/fs/cgroup/memory/memory.max_usage_in_bytes"):
        proc = subprocess.run(
            ["docker", "exec", container_name, "cat", path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            if raw.isdigit():
                return round(int(raw) / (1024 * 1024), 2)
    return None


def _read_triton_metrics(triton_container: str) -> tuple[float, float]:
    code = (
        "import urllib.request; "
        "print(urllib.request.urlopen('http://127.0.0.1:8002/metrics', timeout=5).read().decode())"
    )
    proc = subprocess.run(
        ["docker", "exec", triton_container, "python3", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return parse_triton_batch_counters(proc.stdout)


def _parse_docker_cpu_pct(cpu_field: str) -> float | None:
    stripped = cpu_field.strip()
    if not stripped.endswith("%"):
        return None
    try:
        return round(float(stripped[:-1].strip()), 2)
    except ValueError:
        return None


def compute_profile_peak_cpu(
    snapshots: list[tuple[float, float]],
) -> dict[str, float | None]:
    """Compute per-profile peak CPU% from simultaneous (analyzer, triton) snapshots."""
    if not snapshots:
        return {"analyzer": None, "triton": None, "total": None}
    peak_a = round(max(a for a, _ in snapshots), 2)
    peak_t = round(max(t for _, t in snapshots), 2)
    peak_joint = round(max(a + t for a, t in snapshots), 2)
    return {"analyzer": peak_a, "triton": peak_t, "total": peak_joint}


def _sample_docker_stats(containers: tuple[str, ...]) -> tuple[dict[str, float], dict[str, float]]:
    proc = subprocess.run(
        [
            "docker", "stats", "--no-stream", "--format",
            "{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}", *containers,
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode != 0:
        return {}, {}
    mem_out: dict[str, float] = {}
    cpu_out: dict[str, float] = {}
    for line in proc.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        mib = _parse_docker_mem_to_mib(parts[1])
        if mib is not None:
            mem_out[name] = mib
        if len(parts) >= 3:
            cpu = _parse_docker_cpu_pct(parts[2])
            if cpu is not None:
                cpu_out[name] = cpu
    return mem_out, cpu_out


def _sample_docker_mem_mib(containers: tuple[str, ...]) -> dict[str, float]:
    mem_out, _ = _sample_docker_stats(containers)
    return mem_out


def _post_analyze(
    url: str,
    text: str,
    *,
    expected_values: tuple[str, ...] | None = None,
    timeout: float = 90.0,
) -> dict:
    payload = json.dumps(
        {"text": text, "language": "ru", "score_threshold": 0.35},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{url}/api/v1/analyze",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    started = time.perf_counter()
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            elapsed = time.perf_counter() - started
            entities = body.get("entities")
            if not isinstance(entities, list):
                return {"status": resp.status, "seconds": elapsed, "spans": [], "correct": False}
            spans = sorted(
                (str(e["entity_type"]), int(e["start"]), int(e["end"]))
                for e in entities
            )
            values = expected_values_for_text(text) if expected_values is None else expected_values
            correct = spans_cover_values(text, spans, values)
            return {"status": resp.status, "seconds": elapsed, "spans": spans, "correct": correct}
    except urllib.error.HTTPError as err:
        elapsed = time.perf_counter() - started
        failure_class = f"http_{err.code}"
        try:
            raw = json.loads(err.read().decode("utf-8", errors="replace"))
            detail = raw.get("detail", raw) if isinstance(raw, dict) else raw
            failure_class = parse_503_failure_class(detail, err.code)
        except Exception:
            failure_class = f"http_{err.code}"
        return {"status": err.code, "seconds": elapsed, "failure_class": failure_class, "correct": False}
    except Exception as exc:
        elapsed = time.perf_counter() - started
        return {
            "status": "client_error",
            "seconds": elapsed,
            "failure_class": type(exc).__name__,
            "correct": False,
        }


def summarize_profile_samples(
    samples: list[dict],
    elapsed_seconds: float,
    *,
    triton_avg_batch: float | None,
    peak_memory_mib: dict[str, float | None],
    peak_cpu_pct: dict[str, float | None] | None = None,
) -> dict:
    total = len(samples)
    ok_200_rows = [r for r in samples if r["status"] == 200]
    correct_rows = [r for r in ok_200_rows if r.get("correct") is True]
    invalid_200 = len(ok_200_rows) - len(correct_rows)
    ok_under_60 = [r for r in correct_rows if r["seconds"] <= 60.0]
    lat_ms = [r["seconds"] * 1000.0 for r in correct_rows]
    statuses = dict(Counter(str(r["status"]) for r in samples))
    classes_503 = dict(
        Counter(
            str(r.get("failure_class", "unknown_503"))
            for r in samples
            if r["status"] == 503
        )
    )
    return {
        "requests": total,
        "ok_200": len(ok_200_rows),
        "correct_200": len(correct_rows),
        "invalid_200": invalid_200,
        "ok_under_60s": len(ok_under_60),
        "ok_under_60s_pct": round((len(ok_under_60) / total * 100.0), 2) if total else 0.0,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "rps": round(len(correct_rows) / elapsed_seconds, 3) if elapsed_seconds > 0 else 0.0,
        "latency_ms": {
            "p50": round(percentile(lat_ms, 0.50), 2) if lat_ms else None,
            "p95": round(percentile(lat_ms, 0.95), 2) if lat_ms else None,
            "p99": round(percentile(lat_ms, 0.99), 2) if lat_ms else None,
            "max": round(max(lat_ms), 2) if lat_ms else None,
        },
        "http_statuses": statuses,
        "status_503_classes": classes_503,
        "triton_avg_batch": triton_avg_batch,
        "peak_memory_mib": dict(peak_memory_mib),
        "peak_cpu_pct": dict(peak_cpu_pct) if peak_cpu_pct is not None else {"analyzer": None, "triton": None, "total": None},
    }


def _run_profile_isolated(
    spec: VariantSpec,
    prof: ProfileSpec,
    *,
    analyzer_id: str,
    triton_id: str,
    identity: dict,
    nginx_image: str,
    analyzer_port: int,
    triton_instances: int,
    analyzer_workers: int,
    concurrency_limit: int,
    queue_limit: int,
    triton_cpus: str | None,
    analyzer_cpus: str | None,
    parity_texts: list[str] | None = None,
) -> tuple[dict, dict, list[list[int]], list[list[tuple[str, int, int]]] | None]:
    """Run one profile in fresh isolated containers so RSS/arenas never leak across profiles."""
    prefix = f"ru-ner-bench-{spec.name}-{prof.name}-{uuid.uuid4().hex[:8]}"
    internal_net = prefix + "-net"
    nginx = prefix + "-nginx"
    triton = prefix + "-triton"
    analyzer = prefix + "-analyzer"
    base_url = f"http://127.0.0.1:{analyzer_port}"

    try:
        docker("network", "create", "--internal", internal_net, stdout=subprocess.DEVNULL)
        check_internal_network(internal_net)
        docker(
            "run", "-d", "--name", nginx, "--network", internal_net, "--network-alias", "nginx",
            "-v", f"{ROOT / 'nginx/conf.d/triton.conf'}:/etc/nginx/conf.d/triton.conf:ro",
            nginx_image, stdout=subprocess.DEVNULL,
        )
        triton_args = [
            "run", "-d", "--name", triton, "--network", internal_net, "--network-alias", "ner-triton",
            "-e", f"TRITON_MODEL_INSTANCES={triton_instances}",
        ]
        if triton_cpus:
            triton_args.extend(["--cpus", triton_cpus])
        triton_args.append(triton_id)
        docker(*triton_args, stdout=subprocess.DEVNULL)

        def triton_ready() -> bool:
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

        wait_ready(triton_ready, 180)
        triton_cfg_raw = docker(
            "exec", nginx, "wget", "-qO-", "-T", "5",
            "http://127.0.0.1:8000/v2/models/tiny2/versions/1/config",
            timeout=15, capture_output=True, text=True,
        ).stdout
        triton_input_dims = [
            item["dims"] for item in json.loads(triton_cfg_raw).get("input", [])
        ]

        analyzer_args = [
            "run", "-d", "--name", analyzer,
            "--network", "bridge",
            "-e", f"PRESIDIO_ANALYZER_WORKERS={analyzer_workers}",
            "-e", f"PRESIDIO_ANALYZER_CONCURRENCY_LIMIT={concurrency_limit}",
            "-e", f"PRESIDIO_ANALYZER_QUEUE_LIMIT={queue_limit}",
            "-e", "OMP_NUM_THREADS=1",
            "-e", "MKL_NUM_THREADS=1",
            "-p", f"127.0.0.1:{analyzer_port}:5001",
        ]
        analyzer_args.extend(
            ["-e", f"PRESIDIO_ANALYZER_NER_DYNAMIC_PADDING={'1' if spec.dynamic_padding else '0'}"]
        )
        if analyzer_cpus:
            analyzer_args.extend(["--cpus", analyzer_cpus])
        analyzer_args.append(analyzer_id)
        docker(*analyzer_args, stdout=subprocess.DEVNULL)
        # Connect Analyzer to the internal compute network; Triton and Nginx stay internal-only.
        docker("network", "connect", internal_net, analyzer, stdout=subprocess.DEVNULL)

        health_info: dict = {}

        def analyzer_ready() -> bool:
            nonlocal health_info
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"{base_url}/api/v1/health", timeout=5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        if data.get("status") == "ok" and data.get("ner_state") == "ready":
                            health_info = data
                            return True
            except Exception:
                return False
            return False

        wait_ready(analyzer_ready, 180)
        verify_variant_runtime(
            spec,
            identity=identity,
            triton_input_dims=triton_input_dims,
            health_info=health_info,
        )

        # Profile-matched warmup only (never warm up short profiles with full-window inputs;
        # mixed warmup uses 5 requests covering short, medium, and multi-window long inputs).
        warmup_count = 5 if prof.kind == "mixed" else (1 if prof.kind == "xlarge" else (2 if prof.kind == "long" else 4))
        for text in build_profile_texts(prof.kind, warmup_count, seed=101):
            res = _post_analyze(base_url, text, timeout=prof.timeout_seconds)
            if res["status"] != 200 or not res.get("correct"):
                raise RuntimeError(f"{spec.name}/{prof.name} warmup failed: {res!r}")

        texts = build_profile_texts(prof.kind, prof.requests, seed=20261210)
        mem_snapshots: list[tuple[float, float]] = []
        cpu_snapshots: list[tuple[float, float]] = []
        stop_poll = threading.Event()

        def _record_snapshot() -> None:
            mem_sample, cpu_sample = _sample_docker_stats((analyzer, triton))
            if analyzer in mem_sample and triton in mem_sample:
                mem_snapshots.append((mem_sample[analyzer], mem_sample[triton]))
            if analyzer in cpu_sample and triton in cpu_sample:
                cpu_snapshots.append((cpu_sample[analyzer], cpu_sample[triton]))

        def _poller() -> None:
            while not stop_poll.is_set():
                _record_snapshot()
                stop_poll.wait(0.25)

        before_triton = _read_triton_metrics(triton)
        _record_snapshot()
        poller = threading.Thread(target=_poller, daemon=True)
        poller.start()
        started = time.perf_counter()
        try:
            with ThreadPoolExecutor(max_workers=prof.concurrency) as pool:
                rows = list(pool.map(lambda t: _post_analyze(base_url, t, timeout=prof.timeout_seconds), texts))
        finally:
            elapsed = time.perf_counter() - started
            stop_poll.set()
            poller.join(timeout=15)
            _record_snapshot()
        after_triton = _read_triton_metrics(triton)

        summary = summarize_profile_samples(
            rows,
            elapsed,
            triton_avg_batch=compute_avg_triton_batch(before_triton, after_triton),
            peak_memory_mib=compute_profile_peak_memory(mem_snapshots),
            peak_cpu_pct=compute_profile_peak_cpu(cpu_snapshots),
        )
        summary["cgroup_peak_mib"] = {
            "analyzer": _read_cgroup_peak_mib(analyzer),
            "triton": _read_cgroup_peak_mib(triton),
        }
        print(
            f"BENCH {spec.name:18s} {prof.name:9s} "
            f"rps={summary['rps']:6.2f} p50={summary['latency_ms']['p50']}ms "
            f"p95={summary['latency_ms']['p95']}ms p99={summary['latency_ms']['p99']}ms "
            f"ok<60s={summary['ok_under_60s_pct']}% inv200={summary['invalid_200']} "
            f"503={summary['status_503_classes']} "
            f"batch={summary['triton_avg_batch']} mem={summary['peak_memory_mib']['total']}MiB "
            f"cpu={summary['peak_cpu_pct']['total']}%",
            flush=True,
        )

        parity_findings = None
        if parity_texts is not None:
            parity_findings = []
            for text in parity_texts:
                res = _post_analyze(base_url, text)
                if res["status"] != 200 or not res.get("correct"):
                    raise RuntimeError(f"{spec.name} parity check failed: {res!r}")
                parity_findings.append(res["spans"])

        return summary, health_info, triton_input_dims, parity_findings
    finally:
        subprocess.run(["docker", "rm", "-f", analyzer, triton, nginx], capture_output=True, timeout=30)
        subprocess.run(["docker", "network", "rm", internal_net], capture_output=True, timeout=30)


def _run_variant_series(
    spec: VariantSpec,
    profiles: tuple[ProfileSpec, ...],
    *,
    nginx_image: str,
    analyzer_port: int,
    triton_instances: int,
    analyzer_workers: int,
    concurrency_limit: int,
    queue_limit: int,
    triton_cpus: str | None,
    analyzer_cpus: str | None,
    parity_texts: list[str],
) -> dict:
    analyzer_id = image_id(spec.analyzer_tag)
    triton_id = image_id(spec.triton_tag)
    identity = identities(
        {"presidio-analyzer": analyzer_id, "ner-triton": triton_id},
        contract_root=spec.contract_root or ROOT,
    )

    profile_results: dict[str, dict] = {}
    last_health: dict = {}
    last_dims: list[list[int]] = []
    parity_findings: list[list[tuple[str, int, int]]] | None = None
    parity_profile = next((p.name for p in profiles if p.kind == "mixed"), profiles[-1].name)

    for prof in profiles:
        summary, health_info, triton_dims, p_findings = _run_profile_isolated(
            spec,
            prof,
            analyzer_id=analyzer_id,
            triton_id=triton_id,
            identity=identity,
            nginx_image=nginx_image,
            analyzer_port=analyzer_port,
            triton_instances=triton_instances,
            analyzer_workers=analyzer_workers,
            concurrency_limit=concurrency_limit,
            queue_limit=queue_limit,
            triton_cpus=triton_cpus,
            analyzer_cpus=analyzer_cpus,
            parity_texts=parity_texts if prof.name == parity_profile else None,
        )
        profile_results[prof.name] = summary
        last_health = health_info
        last_dims = triton_dims
        if p_findings is not None:
            parity_findings = p_findings

    return {
        "variant": spec.name,
        "dynamic_padding": spec.dynamic_padding,
        "triton_input_dims": last_dims,
        "model_identity": identity,
        "analysis_signature": last_health.get("analysis_signature"),
        "health_dynamic_padding": last_health.get("ner_dynamic_padding"),
        "profiles": profile_results,
        "parity_findings": parity_findings or [],
    }


def aggregate_series(
    series_runs: list[dict[str, dict]],
    profile_names: list[str],
    *,
    mode: str = "padding",
) -> dict:
    """Average metrics across interleaved series and verify parity within each model contract."""
    variants = list(series_runs[0].keys())
    aggregated: dict[str, dict] = {}
    for vname in variants:
        by_profile: dict[str, dict] = {}
        for pname in profile_names:
            entries = [run[vname]["profiles"][pname] for run in series_runs]

            def _mean(vals: list[float | None]) -> float | None:
                clean = [v for v in vals if v is not None]
                return round(sum(clean) / len(clean), 2) if clean else None

            status_503_total: Counter[str] = Counter()
            for e in entries:
                status_503_total.update(e["status_503_classes"])
            cpu_entries = [e.get("peak_cpu_pct") or {} for e in entries]
            by_profile[pname] = {
                "series_count": len(entries),
                "rps_mean": _mean([e["rps"] for e in entries]),
                "rps_by_series": [e["rps"] for e in entries],
                "p50_ms_mean": _mean([e["latency_ms"]["p50"] for e in entries]),
                "p95_ms_mean": _mean([e["latency_ms"]["p95"] for e in entries]),
                "p95_ms_by_series": [e["latency_ms"]["p95"] for e in entries],
                "p99_ms_mean": _mean([e["latency_ms"]["p99"] for e in entries]),
                "ok_under_60s_pct_mean": _mean([e["ok_under_60s_pct"] for e in entries]),
                "invalid_200_total": sum(int(e.get("invalid_200", 0)) for e in entries),
                "status_503_classes_total": dict(status_503_total),
                "triton_avg_batch_mean": _mean([e["triton_avg_batch"] for e in entries]),
                "peak_memory_mib_max": {
                    "analyzer": max(
                        (e["peak_memory_mib"]["analyzer"] for e in entries if e["peak_memory_mib"]["analyzer"] is not None),
                        default=None,
                    ),
                    "triton": max(
                        (e["peak_memory_mib"]["triton"] for e in entries if e["peak_memory_mib"]["triton"] is not None),
                        default=None,
                    ),
                    "total": max(
                        (e["peak_memory_mib"]["total"] for e in entries if e["peak_memory_mib"]["total"] is not None),
                        default=None,
                    ),
                },
                "peak_cpu_pct_max": {
                    "analyzer": max(
                        (c.get("analyzer") for c in cpu_entries if c.get("analyzer") is not None),
                        default=None,
                    ),
                    "triton": max(
                        (c.get("triton") for c in cpu_entries if c.get("triton") is not None),
                        default=None,
                    ),
                    "total": max(
                        (c.get("total") for c in cpu_entries if c.get("total") is not None),
                        default=None,
                    ),
                },
            }
        aggregated[vname] = {
            "model_identity": series_runs[0][vname]["model_identity"],
            "analysis_signature": series_runs[0][vname]["analysis_signature"],
            "triton_input_dims": series_runs[0][vname].get("triton_input_dims"),
            "profiles": by_profile,
        }

    if mode == "cross-model":
        pr_group = [v for v in ("pr_dynamic", "pr_fixed_fallback") if v in variants]
        main_group = [v for v in ("main_fixed", "main_dynamic") if v in variants]

        def _group_parity(group: list[str]) -> bool:
            if not group:
                return True
            ref = series_runs[0][group[0]]["parity_findings"]
            return all(
                run[vname]["parity_findings"] == ref
                for run in series_runs
                for vname in group
            )

        pr_parity = _group_parity(pr_group)
        main_parity = _group_parity(main_group) if len(main_group) > 1 else None
        parity_ok = pr_parity and (main_parity is not False)
        return {
            "mode": mode,
            "variants": aggregated,
            "parity_ok": parity_ok,
            "parity_groups": {"pr": pr_parity, "main": main_parity},
        }

    ref_findings = series_runs[0][variants[0]]["parity_findings"]
    parity_ok = all(
        run[vname]["parity_findings"] == ref_findings
        for run in series_runs
        for vname in variants
    )
    return {"mode": mode, "variants": aggregated, "parity_ok": parity_ok}


def render_markdown_summary(report: dict) -> str:
    env = report["environment"]
    agg = report["aggregated"]["variants"]
    mode = report["aggregated"].get("mode", "padding")
    lines = [
        f"## Парные замеры x86 ({mode}): main vs PR dynamic vs PR fixed fallback",
        "",
        f"- **Платформа:** `{env['machine']}` / `{env['processor']}` · CPU: `{env['cpu_count']}` · Серий: `{env['series']}` (`ABC` / `CBA`)",
        f"- **Лимиты:** `TRITON_MODEL_INSTANCES={env['triton_instances']}`, `PRESIDIO_ANALYZER_WORKERS={env['analyzer_workers']}`, `CONCURRENCY_LIMIT={env['concurrency_limit']}`, `QUEUE_LIMIT={env['queue_limit']}`",
        f"- **Паритет находок:** `{'OK (0 расхождений)' if report['aggregated']['parity_ok'] else 'MISMATCH'}`",
        "",
        "| Профиль | Вариант | req/s (ср.) | p50, мс | p95, мс (по сериям) | p99, мс | OK <60с | 503 классы | Ср. батч Triton | Пик RAM (A+T), МиБ | Пик CPU (A+T), % |",
        "|---|---|---:|---:|---:|---:|---:|---|---:|---:|---:|",
    ]
    for prof_name in report["profile_names"]:
        for vname in ("main_fixed", "main_dynamic", "pr_dynamic", "pr_fixed_fallback"):
            if vname not in agg:
                continue
            p = agg[vname]["profiles"][prof_name]
            p95_series = "/".join(str(x) for x in p["p95_ms_by_series"])
            s503 = ", ".join(f"{k}:{v}" for k, v in sorted(p["status_503_classes_total"].items())) or "0"
            mem = p["peak_memory_mib_max"]
            mem_str = f"{mem['total']} ({mem['analyzer']}+{mem['triton']})" if mem["total"] is not None else "—"
            cpu = p.get("peak_cpu_pct_max") or {}
            cpu_str = f"{cpu['total']} ({cpu['analyzer']}+{cpu['triton']})" if cpu.get("total") is not None else "—"
            lines.append(
                f"| `{prof_name}` | `{vname}` | {p['rps_mean']} | {p['p50_ms_mean']} | "
                f"{p['p95_ms_mean']} ({p95_series}) | {p['p99_ms_mean']} | "
                f"{p['ok_under_60s_pct_mean']}% | {s503} | {p['triton_avg_batch_mean']} | {mem_str} | {cpu_str} |"
            )
    token_counts = report.get("profile_token_counts")
    if isinstance(token_counts, dict) and token_counts:
        formatted = ", ".join(
            f"`{kind}`={vals['min_tokens']}–{vals['max_tokens']}"
            for kind, vals in token_counts.items()
        )
        lines.append("")
        lines.append(f"- **Pinned tokenizer profile token lengths:** {formatted}")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("padding", "cross-model"), default="padding")
    parser.add_argument("--main-analyzer-image", default="ru-llm-proxy-bench:main-analyzer")
    parser.add_argument("--main-triton-image", default="ru-llm-proxy-bench:main-triton")
    parser.add_argument("--main-dynamic-analyzer-image", default=None)
    parser.add_argument("--main-dynamic-triton-image", default=None)
    parser.add_argument("--pr-analyzer-image", default="ru-llm-proxy-bench:pr-analyzer-dynamic")
    parser.add_argument("--pr-triton-image", default="ru-llm-proxy-bench:pr-triton-dynamic")
    parser.add_argument("--main-expected-revision", default=None)
    parser.add_argument("--main-expected-seq-len", type=int, default=SEQUENCE_LENGTH)
    parser.add_argument("--main-contract-root", type=Path, default=None)
    parser.add_argument("--pr-expected-revision", default=None)
    parser.add_argument("--pr-expected-seq-len", type=int, default=SEQUENCE_LENGTH)
    parser.add_argument("--include-xlarge", action="store_true")
    parser.add_argument("--nginx-image", default="nginx:1.27-alpine")
    parser.add_argument("--analyzer-port", type=int, default=15101)
    parser.add_argument("--series", type=int, default=2)
    parser.add_argument("--triton-instances", type=int, default=2)
    parser.add_argument("--analyzer-workers", type=int, default=1)
    parser.add_argument("--concurrency-limit", type=int, default=2)
    parser.add_argument("--queue-limit", type=int, default=32)
    parser.add_argument("--triton-cpus", default=None)
    parser.add_argument("--analyzer-cpus", default=None)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--markdown", type=Path, default=None)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interruption)

    if args.mode == "cross-model" and args.main_contract_root is None:
        parser.error("--mode cross-model requires --main-contract-root pointing to the base checkout")
    main_contract_root = args.main_contract_root if args.mode == "cross-model" else None

    variants = [
        VariantSpec(
            "main_fixed",
            args.main_analyzer_image,
            args.main_triton_image,
            False,
            args.main_expected_seq_len if args.mode == "cross-model" else SEQUENCE_LENGTH,
            args.main_expected_revision if args.mode == "cross-model" else None,
            contract_root=main_contract_root,
        ),
    ]
    if args.main_dynamic_analyzer_image and args.main_dynamic_triton_image:
        variants.append(
            VariantSpec(
                "main_dynamic",
                args.main_dynamic_analyzer_image,
                args.main_dynamic_triton_image,
                True,
                -1,
                args.main_expected_revision if args.mode == "cross-model" else None,
                contract_root=main_contract_root,
            )
        )
    variants.extend([
        VariantSpec(
            "pr_dynamic",
            args.pr_analyzer_image,
            args.pr_triton_image,
            True,
            -1,
            args.pr_expected_revision if args.mode == "cross-model" else None,
        ),
        VariantSpec(
            "pr_fixed_fallback",
            args.pr_analyzer_image,
            args.pr_triton_image,
            False,
            -1,
            args.pr_expected_revision if args.mode == "cross-model" else None,
        ),
    ])
    profiles = DEFAULT_PROFILES + ((XLARGE_PROFILE,) if args.include_xlarge else ())
    profile_kinds = tuple(dict.fromkeys(p.kind for p in profiles))
    profile_token_counts = measure_profile_token_counts_in_image(
        image_id(args.pr_analyzer_image),
        profile_kinds=profile_kinds,
    )
    parity_texts = build_profile_texts("mixed", 15, seed=20261210)
    series_runs: list[dict[str, dict]] = []

    for s_idx in range(args.series):
        order = list(variants) if s_idx % 2 == 0 else list(reversed(variants))
        print(f"=== SERIES {s_idx + 1}/{args.series}: {[v.name for v in order]} ===", flush=True)
        run_map: dict[str, dict] = {}
        for spec in order:
            run_map[spec.name] = _run_variant_series(
                spec,
                profiles,
                nginx_image=args.nginx_image,
                analyzer_port=args.analyzer_port,
                triton_instances=args.triton_instances,
                analyzer_workers=args.analyzer_workers,
                concurrency_limit=args.concurrency_limit,
                queue_limit=args.queue_limit,
                triton_cpus=args.triton_cpus,
                analyzer_cpus=args.analyzer_cpus,
                parity_texts=parity_texts,
            )
        series_runs.append(run_map)

    first = series_runs[0]
    if args.mode == "padding":
        revisions = {first[v.name]["model_identity"]["revision"] for v in variants}
        if len(revisions) != 1:
            raise RuntimeError(f"Variants used different model revisions: {revisions}")
    else:
        if (
            first["pr_dynamic"]["model_identity"]["revision"]
            != first["pr_fixed_fallback"]["model_identity"]["revision"]
        ):
            raise RuntimeError("pr_dynamic and pr_fixed_fallback used different model revisions")
        if "main_dynamic" in first and (
            first["main_fixed"]["model_identity"]["revision"]
            != first["main_dynamic"]["model_identity"]["revision"]
        ):
            raise RuntimeError("main_fixed and main_dynamic used different model revisions")

    if (
        first["pr_dynamic"]["model_identity"]["onnx_sha256"]
        != first["pr_fixed_fallback"]["model_identity"]["onnx_sha256"]
    ):
        raise RuntimeError("pr_dynamic and pr_fixed_fallback did not reuse the same dynamic ONNX artifact")
    if first["pr_dynamic"]["analysis_signature"] == first["pr_fixed_fallback"]["analysis_signature"]:
        raise RuntimeError("pr_dynamic and pr_fixed_fallback must have distinct analysis_signature values")
    if first["pr_dynamic"]["analysis_signature"] == first["main_fixed"]["analysis_signature"]:
        raise RuntimeError("pr_dynamic and main_fixed must have distinct analysis_signature values")

    profile_names = [p.name for p in profiles]
    aggregated = aggregate_series(series_runs, profile_names, mode=args.mode)
    if not aggregated["parity_ok"]:
        raise RuntimeError("Within-model entity parity mismatch detected during benchmark")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": args.mode,
        "environment": {
            "machine": platform.machine(),
            "processor": platform.processor() or platform.machine(),
            "cpu_count": os.cpu_count(),
            "series": args.series,
            "triton_instances": args.triton_instances,
            "analyzer_workers": args.analyzer_workers,
            "concurrency_limit": args.concurrency_limit,
            "queue_limit": args.queue_limit,
            "triton_cpus": args.triton_cpus,
            "analyzer_cpus": args.analyzer_cpus,
        },
        "profile_names": profile_names,
        "profile_token_counts": profile_token_counts,
        "aggregated": aggregated,
        "series": [
            {
                vname: {k: val for k, val in vdata.items() if k != "parity_findings"}
                for vname, vdata in run.items()
            }
            for run in series_runs
        ],
    }
    write_report(args.report, report)
    md = render_markdown_summary(report)
    print("\n" + md, flush=True)
    if args.markdown:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(md + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
