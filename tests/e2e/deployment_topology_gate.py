#!/usr/bin/env python3
"""Isolated deployment gate: real NER, disposable DBs and mock provider."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))
from deployment import Context, memory_bytes, resources  # noqa: E402
import topology_diagnostics as diagnostics
from ner_test_support import (
    IMAGE_TAGS, check_internal_network, container_states, identities,
    image_id, interruption, write_report,
)


MASTER = "sk-topology-test-only"
PHONE = "+79031234567"
OTHER_PHONE = "+79031234568"
DIAGNOSTIC_LOG_BYTES = 256 * 1024
DIAGNOSTIC_BODY_BYTES = 64 * 1024


class HTTPStatusFailure(AssertionError):
    """Keep response evidence private instead of embedding it in a traceback."""

    def __init__(self, status, expected, body, path, stream=None):
        self.details = {"http_status": status, "expected_status": expected, "path": path, "stream": stream}
        self.response_body = body.encode()
        super().__init__(f"Unexpected HTTP {status} for {path} (stream={stream}); expected {expected}")


def require_http_status(status, body, expected, path, stream=None):
    if status != expected:
        raise HTTPStatusFailure(status, expected, body, path, stream)


def private_diagnostic_file(path, data):
    with path.open("xb") as output:
        os.fchmod(output.fileno(), 0o600)
        output.write(data)


def error_field(payload, name):
    """Read structured nested error details without relying on message text."""
    stack = [(payload, 0)]
    while stack:
        value, depth = stack.pop()
        if depth > 6:
            continue
        if isinstance(value, dict):
            if name in value:
                return value[name]
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, str) and value.startswith("{"):
            try:
                stack.append((json.loads(value), depth + 1))
            except ValueError:
                pass
    return None


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True, stderr=subprocess.DEVNULL, timeout=90).strip()


def request(url, path, payload=None, token=MASTER, headers=False):
    req = urllib.request.Request(url + path, data=None if payload is None else json.dumps(payload).encode(), headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as response:
            result = response.status, response.read().decode()
            return (*result, response.headers) if headers else result
    except urllib.error.HTTPError as exc:
        result = exc.code, exc.read().decode()
        return (*result, exc.headers) if headers else result


def assert_request(url, mode, api, stream, token, phone=PHONE):
    text = f"Телефон клиента {phone}."
    payload = {"model": "mock-chat" if api == "chat/completions" else "mock-responses", "stream": stream}
    payload.update({"messages": [{"role": "user", "content": text}]} if api == "chat/completions" else {"input": text})
    status, body, headers = request(url, "/v1/" + api, payload, token, headers=True)
    try:
        require_http_status(status, body, 422 if mode == "block" else 200, "/v1/" + api, stream)
    except HTTPStatusFailure as failure:
        request_id = headers.get("X-Topology-Request-Id", "")
        if diagnostics.REQUEST_ID.fullmatch(request_id):
            failure.details["request_id"] = request_id
        raise
    if mode == "block":
        assert phone not in body, "Blocked error disclosed PII"
    else:
        assert phone in body, "Original value was not restored"
        assert (OTHER_PHONE if phone == PHONE else PHONE) not in body, "Cross-user mapping leaked"
        assert "<PII_" not in body, "Placeholder escaped to client"
        if stream:
            assert "data:" in body, "Expected SSE response"


def topology_networks(subnet, extended):
    try:
        parent = ipaddress.IPv4Network(subnet)
        # Four /27 or larger networks leave room for every test replica.
        if parent.prefixlen > 25:
            raise ValueError
    except (ValueError, TypeError):
        raise RuntimeError("Test IPv4 subnet must allow four networks of at least 30 hosts") from None
    names = ["ru-llm-proxy", "test-ingress", "codex-lb-proxy", "codex-lb-database"]
    networks = {name: {"ipam": {"config": [{"subnet": str(child)}]}}
                for name, child in zip(names, parent.subnets(prefixlen_diff=2))}
    networks["ru-llm-proxy"]["internal"] = True
    networks["codex-lb-database"]["internal"] = True
    return networks if extended else {name: networks[name] for name in names[:2]}


class Gate:
    def __init__(self, directory, images=None):
        self.directory = Path(directory)
        self.project = "topology-gate-" + uuid.uuid4().hex[:8]
        self.env_file = self.directory / ".env"
        self.env_file.write_text("\n".join([
            f"LITELLM_MASTER_KEY={MASTER}", "LITELLM_SALT_KEY=topology-salt-only",
            "UI_USERNAME=admin", "UI_PASSWORD=topology-ui-only", "POSTGRES_PASSWORD=topology-db-only",
            "LITELLM_DB_URL=postgresql://litellm:topology-db-only@db:5432/litellm",
            "ZAI_API_KEY=test-only", "ZAI_API_KEY_2=test-only", "CODEX_LB_POSTGRES_PASSWORD=topology-codex-db-only",
            "CODEX_LB_API_KEY=sk-test-only", "PII_GUARDRAIL_MODE=mask", "NGINX_HTTP_PORT=0",
            "LITELLM_PORT=0", "CODEX_LB_PORT=0", "CODEX_LB_METRICS_PORT=0", "",
        ]))
        self.env_file.chmod(0o600)
        self.original = self.secrets()
        self.overlay = self.directory / "test.json"
        self.ports_reset = self.directory / "ports-reset.yml"
        self.production_config = self.directory / "production.conf"
        self.stop = threading.Event()
        self.peak_memory = {}
        self.result = {"cases": [], "checks": [], "peak_container_memory_bytes": self.peak_memory, "peak_total_memory_bytes": 0}
        self.last_context = None
        self.previous_peers = {}
        self.ipv4_subnet = None
        self.images = dict(images or IMAGE_TAGS)
        self.result["images"] = dict(self.images)

    def secrets(self):
        return [line for line in self.env_file.read_text().splitlines() if not line.startswith("PII_GUARDRAIL_MODE=")]

    def context(self, stack, topology, mode, resources_file=None, triton_replicas=1):
        self.result["operation"] = "configure"
        if self.ipv4_subnet is None:
            raise RuntimeError("Test IPv4 subnet must be collected before creating the topology")
        networks = topology_networks(self.ipv4_subnet, stack.endswith("codex-lb"))
        os.environ.update(COMPOSE_PROJECT_NAME=self.project, STACK=stack, TOPOLOGY=topology, PII_GUARDRAIL_MODE=mode, PII_MODE_ORIGIN="command line", STACK_START_TIMEOUT="360")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "TOPOLOGY_ENV"):
            os.environ.pop(key, None)
        if topology == "production":
            values = resources(ROOT / "tests/e2e/topology-resources.env")
            if resources_file:
                values.update(resources(Path(resources_file)))
            values["TRITON_REPLICAS"] = str(triton_replicas)
            target = self.directory / "active-resources.env"
            target.write_text("".join(f"{key}={value}\n" for key, value in values.items()))
            os.environ["TOPOLOGY_ENV"] = str(target)
        services = {service: {"container_name": f"{self.project}-{service}"} for service in ("nginx", "db", "redis", "litellm", "presidio-analyzer", "codex-lb", "codex-lb-db")}
        # Triton is scalable and must never receive a fixed container_name.
        services["ner-triton"] = {"image": self.images["ner-triton"], "pull_policy": "never"}
        if topology == "production":
            for service in ("litellm", "presidio-analyzer"):
                services[service].pop("container_name")
        if stack == "litellm-presidio":
            services.pop("codex-lb")
            services.pop("codex-lb-db")
        services["litellm"].update(image=self.images["litellm"], pull_policy="never", volumes=[f"{ROOT}/tests/e2e/litellm-config.topologies.yaml:/app/config.yaml:ro"], environment={"OPENAI_API_KEY": "test-only", "PII_GUARDRAIL_ANALYZER_TIMEOUT_SECONDS": "5", "PII_GUARDRAIL_ANALYZER_CONNECT_TIMEOUT_SECONDS": "1"})
        services["presidio-analyzer"].update(image=self.images["presidio-analyzer"], pull_policy="never")
        for service in services:
            services[service]["healthcheck"] = {"interval": "3s"}
            services[service]["restart"] = "no"
        services["nginx"]["ports"] = ["127.0.0.1:0:80"]
        if topology == "production":
            self.production_config.write_bytes(diagnostics.ROUTE_CONFIG.encode() +
                                               (ROOT / "nginx/conf.d/production.conf").read_bytes())
            services["nginx"]["volumes"] = [f"{self.production_config}:/etc/nginx/conf.d/default.conf:ro"]
            services["nginx"]["ports"] += ["127.0.0.1:0:4000", "127.0.0.1:0:5001"]
        if stack.endswith("codex-lb"):
            services["nginx"]["ports"].append("127.0.0.1:0:2455")
        services["mock-upstream"] = {"image": "python:3.12-slim", "command": ["python", "/mock.py"], "volumes": [f"{ROOT}/tests/e2e/mock_openai_upstream.py:/mock.py:ro"], "environment": {"MOCK_ECHO_CHAT_CONTENT": "true", "MOCK_ECHO_RESPONSES_CONTENT": "true"}, "networks": ["ru-llm-proxy"], "ports": ["127.0.0.1:0:8080"], "labels": {"ru-llm-proxy.topology": topology}}
        if stack.endswith("codex-lb"):
            services["codex-lb"].update(image=self.images["codex-lb"], pull_policy="never")
        # Only the test gateway and mock expose localhost ports. The actual
        # model, Analyzer, LiteLLM and databases have no external network.
        for name in ("nginx", "mock-upstream"):
            services[name]["networks"] = ["ru-llm-proxy", "test-ingress"] + (
                ["codex-lb-proxy"] if name == "nginx" and stack.endswith("codex-lb") else [])
        self.overlay.write_text(json.dumps({"services": services, "networks": networks}))
        self.ports_reset.write_text("services:\n" + "".join(f"  {service}:\n    ports: !reset []\n" for service in services if service != "mock-upstream"))
        ctx = Context(env_file=str(self.env_file))
        ctx.files.extend([str(self.ports_reset), str(self.overlay)])
        self.last_context = ctx
        return ctx

    def url(self, ctx, service, port):
        for item in ctx.containers():
            if not item["State"].get("Running") or item["Config"]["Labels"].get("com.docker.compose.service") != service:
                continue
            for binding in item["NetworkSettings"]["Ports"].get(f"{port}/tcp") or []:
                host = binding.get("HostIp") or ""
                if host in {"", "0.0.0.0", "127.0.0.1"}:
                    local = "127.0.0.1"
                elif host in {"::", "::1"}:
                    local = "[::1]"
                else:
                    continue
                published = binding.get("HostPort", "")
                if isinstance(published, str) and published.isascii() and published.isdecimal() and 1 <= int(published) <= 65535:
                    return f"http://{local}:{int(published)}"
        raise RuntimeError(f"No local published TCP port for {service}:{port}")

    def sample_memory(self):
        while not self.stop.is_set():
            ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={self.project}").split()
            if ids:
                try:
                    rows = docker("stats", "--no-stream", "--format", "{{json .}}", *ids)
                    total = 0
                    for line in rows.splitlines():
                        row = json.loads(line)
                        used = memory_bytes(row["MemUsage"].split("/")[0].replace(" ", ""))
                        name = row["Name"]
                        self.peak_memory[name] = max(used, self.peak_memory.get(name, 0))
                        total += used
                    self.result["peak_total_memory_bytes"] = max(total, self.result["peak_total_memory_bytes"])
                except (subprocess.CalledProcessError, ValueError, RuntimeError):
                    pass
            self.stop.wait(2)

    def redis(self, ctx, *args):
        return ctx.compose("exec", "-T", "redis", "redis-cli", "--raw", *args, capture=True).strip()

    def check_glm_session(self, ctx, url, token, previous):
        payload = {"model": "glm-5.3-flash", "metadata": {"session_id": "gate-dialogue"},
                   "messages": [{"role": "user", "content": "ok"}]}
        for _ in range(2):
            status, body, headers = request(url, "/v1/chat/completions", payload, token, headers=True)
            require_http_status(status, body, 200, "/v1/chat/completions")
            route = headers.get("x-litellm-model-id")
            assert route in ("glm-5-3-flash-zai-coding-primary", "glm-5-3-flash-zai-coding-secondary")
            assert previous is None or previous == route, "GLM session changed during topology switch"
            previous = route
        pin, = self.redis(ctx, "KEYS", "ru:zai:session:v1:*").splitlines()
        assert self.redis(ctx, "HGET", pin, "route") == previous
        assert self.redis(ctx, "HGET", pin, "pending") == "0"
        assert 3500 < int(self.redis(ctx, "TTL", pin)) <= 3600
        return previous

    def verify_state(self, ctx, first=False):
        self.result["operation"] = "verify-state"
        if first:
            self.redis(ctx, "SET", "topology-gate:sentinel", "preserved")
            ctx.compose("exec", "-T", "db", "psql", "-U", "litellm", "-c", "CREATE TABLE topology_gate (value text); INSERT INTO topology_gate VALUES ('preserved');", capture=True)
        assert self.redis(ctx, "GET", "topology-gate:sentinel") == "preserved", "Redis state lost during switch"
        assert "preserved" in ctx.compose("exec", "-T", "db", "psql", "-U", "litellm", "-Atc", "SELECT value FROM topology_gate;", capture=True), "PostgreSQL state lost during switch"
        if ctx.extended:
            if first:
                ctx.compose("exec", "-T", "codex-lb-db", "psql", "-U", "codex_lb", "-c", "CREATE TABLE topology_gate (value text); INSERT INTO topology_gate VALUES ('preserved');", capture=True)
                ctx.compose("exec", "-T", "codex-lb", "python", "-c", "from pathlib import Path; Path('/var/lib/codex-lb/topology-gate-sentinel').write_text('preserved')", capture=True)
            assert "preserved" in ctx.compose("exec", "-T", "codex-lb-db", "psql", "-U", "codex_lb", "-Atc", "SELECT value FROM topology_gate;", capture=True), "codex-lb PostgreSQL state lost during switch"
            assert ctx.compose("exec", "-T", "codex-lb", "cat", "/var/lib/codex-lb/topology-gate-sentinel", capture=True) == "preserved", "codex-lb data volume lost during switch"
        assert self.secrets() == self.original, "Secrets changed during switch"
        info = ctx.compose("exec", "-T", "redis", "cat", "/proc/meminfo", capture=True)
        self.result.setdefault("vm_memory_samples", []).append({line.split(":")[0]: line.split(":")[1].strip() for line in info.splitlines() if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"))})
        for item in ctx.containers():
            assert not item["State"].get("OOMKilled"), "Container was OOM-killed"
            assert item["RestartCount"] == 0, "Unexpected restart"
            service = item["Config"]["Labels"].get("com.docker.compose.service")
            if ctx.topology == "production" and service in ctx.counts:
                configured = ctx.model["services"][service]
                assert item["HostConfig"]["Memory"] == int(configured["mem_limit"]), f"{service}: memory {item['HostConfig']['Memory']} != {configured['mem_limit']}"
                assert item["HostConfig"]["NanoCpus"] == int(float(configured["cpus"]) * 1e9), f"{service}: CPU {item['HostConfig']['NanoCpus']} != {configured['cpus']}"

    def replica_request(self, ctx, item, payload, token, api="chat/completions"):
        mock = next(entry for entry in ctx.containers() if entry["Config"]["Labels"].get("com.docker.compose.service") == "mock-upstream")
        shared = set(item["NetworkSettings"]["Networks"]) & set(mock["NetworkSettings"]["Networks"])
        address = item["NetworkSettings"]["Networks"][next(iter(shared))]["IPAddress"]
        code = "import json,sys,urllib.request,urllib.error; data=json.load(sys.stdin); req=urllib.request.Request(data['url'], data=json.dumps(data['payload']).encode(), headers={'Authorization':'Bearer '+data['token'],'Content-Type':'application/json'});\ntry:\n r=urllib.request.urlopen(req,timeout=30); print(json.dumps({'status':r.status,'body':r.read().decode()}))\nexcept urllib.error.HTTPError as e:\n print(json.dumps({'status':e.code,'body':e.read().decode()}))"
        result = subprocess.run(["docker", "exec", "-i", mock["Id"], "python", "-c", code], input=json.dumps({"url": f"http://{address}:4000/v1/{api}", "payload": payload, "token": token}), text=True, capture_output=True, timeout=40)
        if result.returncode:
            raise RuntimeError(f"Per-replica test connection failed: {result.stderr[-500:]}")
        return json.loads(result.stdout)

    def metrics(self, item, port):
        return docker("exec", item["Id"], "python3", "-c", f"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:{port}/metrics', timeout=10).read().decode())")

    def cache_hits(self, item):
        prefix = 'ru_pii_guardrail_analysis_cache_requests_total{result="hit"} '
        return sum(float(line[len(prefix):]) for line in self.metrics(item, 4000).splitlines() if line.startswith(prefix))

    def responses_history(self, ctx, token):
        from check_responses_history import decode

        replicas = [item for item in ctx.containers() if item["Config"]["Labels"].get("com.docker.compose.service") == "litellm"]
        assert len(replicas) >= 2
        for stream in (False, True):
            previous = None
            for index, (text, expected) in enumerate([
                (PHONE, [PHONE]), (OTHER_PHONE, [PHONE, OTHER_PHONE]),
                ("Repeat both phones", [PHONE, OTHER_PHONE]),
            ]):
                payload = {"model": "mock-responses", "input": text, "stream": stream,
                           "metadata": {"test_history": "STATEFUL_HISTORY"}}
                if previous:
                    payload["previous_response_id"] = previous
                result = self.replica_request(ctx, replicas[index % 2], payload, token, "responses")
                require_http_status(result["status"], result["body"], 200, "/v1/responses", stream)
                previous, restored = decode(result["body"], stream)
                assert all(value in restored for value in expected), restored
                assert "<PHONE_NUMBER_" not in restored, restored
        self.result["checks"].append(
            f"{ctx.stack}: Responses history restored across two LiteLLM processes, both stream modes"
        )

    def analyzer_failure_responses(self, ctx, token):
        from analyzer_routing_checks import fixture_request
        from ner_test_support import wait_ready

        self.result["operation"] = "analyzer-failure-responses"
        url, route = self.url(ctx, "nginx", 80), self.url(ctx, "nginx", 5001)
        status, body = request(route, "/api/v1/health")
        require_http_status(status, body, 200, "/api/v1/health")
        health = json.loads(body)
        original = self.production_config.read_bytes()
        target = b"server presidio-analyzer:5001 resolve;"
        assert original.count(target) == 1
        fixture = self.project + "-failure-fixture"
        network = ctx.model["networks"]["ru-llm-proxy"]["name"]
        mock = self.url(ctx, "mock-upstream", 8080)
        request(mock, "/capture/reset", {})
        try:
            docker("run", "-d", "--name", fixture, "--network", network,
                   "--network-alias", "analyzer-failure-fixture",
                   "--label", "com.docker.compose.project=" + self.project,
                   "--label", "com.docker.compose.oneoff=True",
                   "-v", f"{ROOT}/tests/e2e/mock_capacity_analyzer.py:/fixture.py:ro",
                   "python:3.12-slim", "python", "/fixture.py")

            def fixture_ready():
                try:
                    return fixture_request(fixture, "http://127.0.0.1:5001/_stats")["status"] == 200
                except (RuntimeError, subprocess.SubprocessError):
                    return False

            wait_ready(fixture_ready, 30)
            fixture_request(fixture, "http://127.0.0.1:5001/_control", {"mode": "overloaded", "health": health})
            self.production_config.write_bytes(original.replace(target, b"server analyzer-failure-fixture:5001 resolve;"))
            ctx.compose("exec", "-T", "nginx", "nginx", "-t", capture=True)
            ctx.compose("exec", "-T", "nginx", "nginx", "-s", "reload", capture=True)
            time.sleep(2)
            for mode, expected, field, value, retry in (
                ("overloaded", "analyzer_overloaded", "reason", "queue_timeout", "7"),
                ("unavailable", "analyzer_unavailable", "failure_class", "not_ready", "1"),
            ):
                fixture_request(fixture, "http://127.0.0.1:5001/_control", {"mode": mode, "health": health})
                for api in ("chat/completions", "responses"):
                    for stream in (False, True):
                        text = f"Телефон клиента {PHONE}. {ctx.stack} {ctx.mode} {mode} {api} {stream}."
                        payload = {"model": "mock-chat" if api == "chat/completions" else "mock-responses", "stream": stream}
                        payload.update({"messages": [{"role": "user", "content": text}]} if api == "chat/completions" else {"input": text})
                        status, body, headers = request(url, "/v1/" + api, payload, token, headers=True)
                        require_http_status(status, body, 503, "/v1/" + api, stream)
                        error = json.loads(body)["error"]
                        assert error["type"] == expected and error_field(error, field) == value
                        assert headers.get("Retry-After") == retry
                        assert PHONE not in body
            assert json.loads(request(mock, "/capture")[1])["provider_requests"] == 0
        finally:
            self.production_config.write_bytes(original)
            try:
                ctx.compose("exec", "-T", "nginx", "nginx", "-s", "reload", capture=True)
            finally:
                subprocess.run(["docker", "rm", "-f", fixture], capture_output=True, timeout=30)
        time.sleep(2)
        ctx.health(60)
        for api in ("chat/completions", "responses"):
            for stream in (False, True):
                assert_request(url, ctx.mode, api, stream, token)
        capture = json.loads(request(mock, "/capture")[1])
        assert capture["provider_requests"] == (4 if ctx.mode == "mask" else 0)
        assert not capture["provider_saw_raw_phone"]
        self.result["checks"].append({"check": "analyzer_failure_responses", "stack": ctx.stack,
            "mode": ctx.mode, "status": "passed", "failed_requests": 8,
            "failed_provider_requests": 0, "recovered_requests": 4})

    @contextmanager
    def step(self, name):
        event = {"step": name, "started_utc": datetime.now(timezone.utc).isoformat(), "status": "failed"}
        self.result.setdefault("steps", []).append(event)
        started = time.monotonic()
        try:
            yield
            event["status"] = "passed"
        finally:
            event["elapsed_ms"] = round((time.monotonic() - started) * 1000)

    def exercise(self, ctx, token, other_token):
        self.result["operation"] = "exercise"
        url = self.url(ctx, "nginx", 80)
        mock = self.url(ctx, "mock-upstream", 8080)
        request(mock, "/capture/reset", {})
        for api in ("chat/completions", "responses"):
            for stream in (False, True):
                with self.step(api + ("-stream" if stream else "-plain")):
                    assert_request(url, ctx.mode, api, stream, token)
        capture = json.loads(request(mock, "/capture")[1])
        assert capture["provider_requests"] == (0 if ctx.mode == "block" else 4), capture
        assert capture["provider_saw_raw_phone"] is False
        if ctx.mode == "mask":
            assert capture["provider_saw_pii_placeholder"] is True
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(assert_request, url, "mask", "responses", True, key, phone) for key, phone in ((token, PHONE), (other_token, OTHER_PHONE))]
                for future in futures:
                    future.result()
            if ctx.topology == "production":
                self.responses_history(ctx, token)
        payload = {"model": "mock-chat", "messages": [{"role": "user", "content": f"Телефон клиента {PHONE}."}]}
        assert self.redis(ctx, "KEYS", "pii_analysis_cache:v1:*")
        for item in ctx.containers():
            if item["Config"]["Labels"].get("com.docker.compose.service") == "litellm":
                hits = self.cache_hits(item)
                result = self.replica_request(ctx, item, payload, token)
                require_http_status(result["status"], result["body"], 422 if ctx.mode == "block" else 200,
                                    "/v1/chat/completions", False)
                assert (PHONE in result["body"]) == (ctx.mode == "mask")
                assert self.cache_hits(item) > hits, "Replica did not reuse shared analysis cache"
        assert self.redis(ctx, "KEYS", "pii_mapping:*") == "", "Mapping not cleaned after response"
        for item in ctx.containers():
            service = item["Config"]["Labels"].get("com.docker.compose.service")
            if service in {"litellm", "presidio-analyzer", "ner-triton"}:
                port = {"litellm": 4000, "presidio-analyzer": 5001, "ner-triton": 8002}[service]
                metrics = self.metrics(item, port)
                prefix = {"litellm": "ru_pii_guardrail_", "presidio-analyzer": "ru_presidio_analyzer_", "ner-triton": "nv_inference_"}[service]
                assert prefix in metrics
        self.result["cases"].append({"stack": ctx.stack, "topology": ctx.topology, "mode": ctx.mode,
            "replicas": ctx.counts, "status": "passed", "steps": list(self.result["steps"]),
            "resources_scope": "functional test limits, not production recommendation"})
        print("CASE PASSED", ctx.stack, ctx.topology, ctx.mode, flush=True)

    def resilience(self, ctx, token):
        self.result["operation"] = "resilience"
        url = self.url(ctx, "nginx", 80)
        lite = [item for item in ctx.containers() if item["Config"]["Labels"].get("com.docker.compose.service") == "litellm"]
        with self.step("stop-litellm"):
            docker("stop", lite[0]["Id"])
        with self.step("surviving-litellm"):
            time.sleep(2)
            assert_request(url, "mask", "responses", True, token)
        with self.step("restore-litellm"):
            ctx.start()
        url = self.url(ctx, "nginx", 80)
        analyzers = [item for item in ctx.containers() if item["Config"]["Labels"].get("com.docker.compose.service") == "presidio-analyzer"]
        with self.step("stop-analyzers"):
            docker("stop", *(item["Id"] for item in analyzers))
        mock = self.url(ctx, "mock-upstream", 8080)
        request(mock, "/capture/reset", {})
        with self.step("require-503"):
            status, body = request(url, "/v1/chat/completions", {"model": "mock-chat", "messages": [{"role": "user", "content": "Телефон другого клиента +79031234569."}]}, token)
            require_http_status(status, body, 503, "/v1/chat/completions")
            assert "+79031234569" not in body
            assert json.loads(request(mock, "/capture")[1])["provider_requests"] == 0
        snapshot = ctx.containers()
        self.previous_peers = diagnostics.peers(snapshot)
        before_restart = {item["Id"] for item in snapshot if item["Config"]["Labels"].get("com.docker.compose.service") in ctx.counts}
        with self.step("force-recreate"):
            ctx.start(force=True)
        with self.step("verify-restart"):
            assert not before_restart & {item["Id"] for item in ctx.containers()}, "Forced restart did not recreate all managed containers"
            self.verify_state(ctx)
        self.result["checks"].append("New SSE request succeeds with one LiteLLM replica stopped; all Analyzer unavailable: 503 without provider call; full sequential restart preserves shared state")
        custom = self.directory / "resources.env"
        custom.write_text("LITELLM_REPLICAS=3\nANALYZER_REPLICAS=2\n")
        scaled = self.context(ctx.stack, "production", "mask", custom, ctx.counts["ner-triton"])
        with self.step("scale-up"):
            scaled.start()
            self.verify_state(scaled)
            assert_request(self.url(scaled, "nginx", 80), "mask", "responses", True, token)
        self.previous_peers = diagnostics.peers(scaled.containers())
        ctx = self.context(ctx.stack, "production", "mask", triton_replicas=ctx.counts["ner-triton"])
        with self.step("scale-down"):
            ctx.start()
        with self.step("verify-scale-down"):
            self.verify_state(ctx)
        self.result["checks"].append("Scale test LiteLLM/Analyzer 2/2 -> 3/2 -> 2/2: state and virtual key preserved, changed Docker DNS pools serve requests")
        return ctx

    def run(self):
        from analyzer_routing_checks import check_analyzer_responses
        from node_routing_checks import check_node_responses
        from node_timeout_budget_checks import check_budget
        from node_role_checks import check_node_roles
        from triton_routing_checks import check_no_replay, check_replica_recovery

        monitor = threading.Thread(target=self.sample_memory, daemon=True)
        monitor.start()
        try:
            self.result["phase"] = "identity"
            self.images = {name: image_id(tag) for name, tag in self.images.items()}
            self.result["images"] = dict(self.images)
            self.result["model"] = identities(self.images)
            self.result["phase"] = "no-replay"
            no_replay = check_no_replay()
            self.ipv4_subnet = no_replay["ipv4_subnet"]
            self.result["checks"].append(no_replay)
            self.result["phase"] = "analyzer-routing"
            self.result["checks"].append(check_analyzer_responses())
            self.result["phase"] = "node-routing"
            self.result["node_routing"] = {}
            self.result["checks"].append(check_node_responses(budget_probe=check_budget,
                                                            diagnostic=self.result["node_routing"]))
            self.result["phase"] = "node-roles"
            self.result["checks"].append(check_node_roles(self.images))
            for stack in ("litellm-presidio", "litellm-presidio-codex-lb"):
                token = None
                affinity = None
                glm_route = None
                for topology, mode, count in (("functional", "mask", 1), ("production", "mask", 1),
                                              ("production", "mask", 2), ("production", "block", 2),
                                              ("functional", "block", 1)):
                    self.result["phase"] = f"{stack}/{topology}/{mode}/triton={count}"
                    self.previous_peers = {}
                    self.result["steps"] = []
                    ctx = self.context(stack, topology, mode, triton_replicas=count)
                    assert ctx.counts["ner-triton"] == count
                    assert not ctx.model["services"]["ner-triton"].get("container_name")
                    assert not ctx.model["services"]["ner-triton"].get("ports")
                    ctx.compose("up", "-d", "--no-build", "--no-deps", "mock-upstream")
                    self.result["operation"] = "start"
                    with self.step("start"):
                        ctx.start()
                    check_internal_network(ctx.model["networks"]["ru-llm-proxy"]["name"])
                    self.verify_state(ctx, first=token is None)
                    url = self.url(ctx, "nginx", 80)
                    if token is None:
                        status, body = request(url, "/key/generate", {"models": ["mock-chat", "mock-responses", "glm-5.3-flash"], "key_alias": "topology-gate"})
                        require_http_status(status, body, 200, "/key/generate")
                        token = json.loads(body)["key"]
                        status, body = request(url, "/key/generate", {"models": ["mock-chat", "mock-responses"], "key_alias": "topology-gate-other"})
                        require_http_status(status, body, 200, "/key/generate")
                        other_token = json.loads(body)["key"]
                    status, body, headers = request(url, "/v1/chat/completions", {"model": "mock-chat", "messages": [{"role": "user", "content": "ok"}]}, token, headers=True)
                    require_http_status(status, body, 200, "/v1/chat/completions")
                    current = headers.get("x-litellm-model-id")
                    assert current and (affinity is None or affinity == current), "Affinity changed after topology/policy switch"
                    affinity = current
                    caller_pins = self.redis(ctx, "KEYS", "deployment_affinity:v1:*").splitlines()
                    assert caller_pins and all(0 < int(self.redis(ctx, "TTL", k)) <= 86400 for k in caller_pins)
                    glm_route = self.check_glm_session(ctx, url, token, glm_route)
                    assert set(self.redis(ctx, "KEYS", "deployment_affinity:v1:*").splitlines()) == set(caller_pins)
                    if ctx.extended and topology == "production" and mode == "mask" and count == 2:
                        check_replica_recovery(self, ctx, token)
                        ctx = self.resilience(ctx, token)
                    self.exercise(ctx, token, other_token)
                    if topology == "production" and count == 2:
                        self.analyzer_failure_responses(ctx, token)
                    if ctx.extended:
                        status, body = request(self.url(ctx, "nginx", 2455), "/health/ready")
                        require_http_status(status, body, 200, "/health/ready")
                ctx.compose("down", "-v", "--remove-orphans")
            self.result["checks"].append("Both topologies, both policies, both stacks, both APIs/stream modes; state/secrets, shared analysis cache hits, limits, per-replica readiness/metrics and mapping cleanup")
            self.result.update(status="passed", phase="completed")
        except BaseException as exc:
            self.result.update(status="failed", error_type=type(exc).__name__)
            origin = exc.__traceback__
            while origin is not None and origin.tb_next is not None:
                origin = origin.tb_next
            if origin is not None:
                self.result["failure_origin"] = {"file": Path(origin.tb_frame.f_code.co_filename).name,
                                                 "function": origin.tb_frame.f_code.co_name,
                                                 "line": origin.tb_lineno}
            try:
                self.capture_failure(exc)
            except Exception as diagnostic_error:
                self.result["diagnostics"] = {"status": "failed", "error_type": type(diagnostic_error).__name__}
            raise
        finally:
            self.stop.set()
            monitor.join(timeout=15)
            self.cleanup()

    def capture_failure(self, exc):
        # Outside the disposable Compose directory and public CI JSON artifacts.
        directory = Path(tempfile.mkdtemp(prefix="ru-proxy-topology-diagnostics-"))
        report = {"directory": str(directory), "phase": self.result.get("phase"),
                  "operation": self.result.get("operation"), "status": "saved", "containers": [], "errors": []}
        self.result["diagnostics"] = report
        if isinstance(exc, HTTPStatusFailure):
            report["http_failure"] = dict(exc.details, response_bytes=len(exc.response_body),
                                          response_truncated=len(exc.response_body) > DIAGNOSTIC_BODY_BYTES)
            private_diagnostic_file(directory / "response.body", exc.response_body[:DIAGNOSTIC_BODY_BYTES])
        rows = []
        if self.last_context is not None:
            try:
                rows = self.last_context.containers()
            except Exception as error:
                report["errors"].append({"operation": "inspect", "error_type": type(error).__name__})
        current_peers = diagnostics.peers(rows)
        for row in rows:
            item = {"id": row["Id"], "name": row["Name"].lstrip("/"), "image_id": row["Image"],
                    "service": row["Config"]["Labels"].get("com.docker.compose.service"),
                    "status": row["State"]["Status"], "health": row["State"].get("Health", {}).get("Status"),
                    "oom_killed": row["State"].get("OOMKilled"), "restarts": row["RestartCount"],
                    "addresses": {name: {key: value.get(key) for key in ("IPAddress", "GlobalIPv6Address")}
                                  for name, value in row["NetworkSettings"]["Networks"].items()}}
            report["containers"].append(item)
            state = row["State"]
            item.update(started_at=diagnostics.timestamp(state.get("StartedAt")),
                        finished_at=diagnostics.timestamp(state.get("FinishedAt")),
                        exit_code=state.get("ExitCode") if not state.get("Running") else None)
            try:
                log = subprocess.run(["docker", "logs", "--timestamps", "--tail", "200", row["Id"]],
                                     capture_output=True, timeout=15)
                data = log.stdout + log.stderr
                item.update(log_exit_code=log.returncode, log_truncated=len(data) > DIAGNOSTIC_LOG_BYTES)
                private_diagnostic_file(directory / (row["Id"][:12] + ".log"), data[-DIAGNOSTIC_LOG_BYTES:])
                lines = data[-DIAGNOSTIC_LOG_BYTES:].decode(errors="replace").splitlines()
                if item["service"] == "presidio-analyzer":
                    item["startup"] = diagnostics.startup_events(lines, item["started_at"])
                elif item["service"] == "nginx":
                    report["routes"] = diagnostics.route_events(lines, self.previous_peers, current_peers)
            except (OSError, subprocess.SubprocessError) as error:
                report["errors"].append({"operation": "logs", "container_id": row["Id"],
                                         "error_type": type(error).__name__})
        if report["errors"]:
            report["status"] = "partial"
        private_diagnostic_file(directory / "state.json", (json.dumps(report, indent=2) + "\n").encode())

    def cleanup(self):
        ctx = self.last_context
        if ctx is None:
            self.result["cleanup_ok"] = True
            return
        try:
            try:
                self.result["final_containers"] = container_states(ctx.container_ids())
            finally:
                subprocess.run(ctx.command + ["down", "-v", "--remove-orphans"],
                               env=ctx.environment, cwd=ROOT, check=True, timeout=90)
            self.result["cleanup_ok"] = not ctx.container_ids() and all(
                not docker(kind, "ls", "-q", "--filter", f"label=com.docker.compose.project={self.project}")
                for kind in ("network", "volume"))
            if not self.result["cleanup_ok"]:
                raise RuntimeError("Test deployment resources remained after cleanup")
        except BaseException:
            self.result.update(status="failed", cleanup_ok=False)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interruption)
    with tempfile.TemporaryDirectory(prefix="ru-proxy-topologies-") as directory:
        gate = Gate(directory)
        try:
            gate.run()
            gate.result["status"] = "passed"
            print(f"Topology gate passed: {len(gate.result['cases'])} cases; sampled peak container memory {gate.result['peak_total_memory_bytes'] / 1024**3:.2f} GiB", flush=True)
        except BaseException as exc:
            gate.result.update(status="failed", error_type=type(exc).__name__)
            raise
        finally:
            write_report(args.report, gate.result)


if __name__ == "__main__":
    main()
