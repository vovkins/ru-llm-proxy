"""Real LiteLLM and both Nginx gateways; isolated synthetic Analyzer, inspection and pool."""
import json
import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

from dmz_inspection import HOST, IPV4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT / "scripts"))


def pool():
    from http.server import ThreadingHTTPServer
    import threading
    from mock_openai_upstream import Handler

    correlations, lock = [], threading.Lock()

    class Backend(Handler):
        def do_GET(self):
            if self.path == "/correlation":
                with lock:
                    return self._write_json(200, list(correlations))
            if self.path == "/v1/models":
                if self.headers.get("Authorization") != "Bearer synthetic-pool-key":
                    return self._write_json(401, {})
                return self._write_json(200, {"data": [{"id": "lab"}]})
            super().do_GET()

        def record_correlation(self, status):
            if self.path in ("/v1/responses", "/v1/chat/completions"):
                with lock:
                    correlations.append({"request_id": self.headers.get("X-Request-ID"),
                                         "duplicate": self.headers.get("Request-ID"),
                                         "status": status, "path": self.path})

        def _write_json(self, status, body, *args, **kwargs):
            self.record_correlation(status)
            return super()._write_json(status, body, *args, **kwargs)

        def _write_sse(self, events, **kwargs):
            self.record_correlation(200)
            if "EMPTY_BEFORE_DELTA" in json.dumps(events):
                events = []
            super()._write_sse(events, **kwargs)

    ThreadingHTTPServer(("0.0.0.0", 2455), Backend).serve_forever()


def certificate(folder, name, san):
    cert, key = folder / (name + ".crt"), folder / (name + ".key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", key, "-out", cert, "-subj", "/CN=" + name,
                    "-addext", "subjectAltName=" + san, "-addext", "basicConstraints=critical,CA:FALSE"],
                   stderr=subprocess.DEVNULL, check=True)
    return cert, key


def prepare(folder, project, mode):
    from dmz_server import check_tls, render
    ipv4 = mode == "ipv4"
    authority = (IPV4 if ipv4 else HOST) + (":2455" if mode != "default" else "")
    cert, key = certificate(folder, "lab", "IP:" + IPV4 if ipv4 else "DNS:" + HOST)
    origin, origin_key = certificate(folder, "server", "IP:" + IPV4 if ipv4 else
                                     f"DNS:{HOST},DNS:admin.example.test,DNS:gateway")
    tls = dict(DMZ_API_HOST=HOST, DMZ_ADMIN_HOST="admin.example.test",
               DMZ_API_BIND_IP="192.0.2.1", DMZ_ADMIN_BIND_IP="192.0.2.2",
               DMZ_ALLOWED_PROXY_IPS="172.16.0.0/12,192.168.0.0/16,10.0.0.0/8",
               DMZ_ALLOWED_ADMIN_IPS="192.0.2.4/32", DMZ_TLS_CERT_FILE=origin,
               DMZ_TLS_KEY_FILE=origin_key, DMZ_CA_FILE=origin)
    if ipv4:
        tls.update(DMZ_API_HOST=IPV4, DMZ_ADMIN_HOST=IPV4)
    if mode != "default":
        tls.update(DMZ_API_BIND_IP=IPV4, DMZ_ADMIN_BIND_IP=IPV4,
                   DMZ_API_PORT="2455", DMZ_ALLOWED_PROXY_IPS="192.0.2.5", DMZ_ALLOWED_ADMIN_IPS="192.0.2.6")
    check_tls(tls)
    conf = folder / "gateway.conf"
    conf.write_text(render(tls, False))
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], LITELLM_MASTER_KEY="sk-" + secrets.token_hex(24),
               LITELLM_SALT_KEY=secrets.token_hex(24), POSTGRES_PASSWORD="fixture",
               LITELLM_DB_URL="postgresql://litellm:fixture@db:5432/litellm",
               HTTPS_PROXY="http://inspection:3128", CODEX_LB_BASE_URL=f"https://{authority}/v1",
               CODEX_LB_API_KEY="synthetic-pool-key", LITELLM_REPLICAS="1")
    config = subprocess.check_output(["docker", "compose", "-p", project, "--env-file", os.devnull,
        "-f", "docker-compose.yml", "-f", "docker-compose.remote.yml", "-f", "docker-compose.production.yml",
        "config", "--format", "json"], cwd=ROOT, env=env, stderr=subprocess.DEVNULL)
    services = json.loads(config)["services"]
    services = {k: services[k] for k in ("litellm", "nginx", "redis", "db")}
    for item in services.values():
        for field in ("container_name", "ports", "depends_on", "build", "restart"):
            item.pop(field, None)
        item["networks"] = ["inside"]
        item["healthcheck"]["interval"] = "4s"
    lite = services["litellm"]
    services["db"]["image"] = os.getenv("LAB_DB_IMAGE", services["db"]["image"])
    base = (ROOT / "litellm/Dockerfile").read_text().split("FROM ")[1].split()[0]
    lite["image"] = os.getenv("LAB_LITELLM_IMAGE", base)
    lite["volumes"].append(f"{cert}:/lab.crt:ro")
    lite["environment"].update(SSL_CERT_FILE="/lab.crt", REQUESTS_CA_BUNDLE="/lab.crt",
                               LITELLM_LOCAL_MODEL_COST_MAP="True", DISABLE_ADMIN_UI="True")
    trust = f"{origin}:/tls/server.crt:ro"
    tls_mounts = [f"{cert}:/tls/lab.crt:ro", f"{key}:/tls/lab.key:ro", trust]
    services["gateway"] = dict(image=services["nginx"]["image"], networks=["outside"],
        entrypoint=["sh", "/etc/nginx/start.sh"],
        volumes=[trust, f"{origin_key}:/tls/server.key:ro",
                 f"{ROOT}/nginx/nginx.conf:/etc/nginx/nginx.conf:ro",
                 f"{ROOT}/nginx/start.sh:/etc/nginx/start.sh:ro",
                 f"{conf}:/etc/nginx/conf.d/default.conf:ro"])
    for name, nets, port in (("presidio-analyzer", ["inside"], 5001), ("codex-lb", ["outside"], 2455),
                             ("inspection", ["inside", "outside"], 3128)):
        script = "dmz_inspection.py" if name == "inspection" else "mock_openai_upstream.py"
        services[name] = dict(image=os.getenv("LAB_POOL_IMAGE", "ru-llm-proxy-codex-lb:latest"),
            entrypoint=["python", "-B", "/lab/" + script], networks=nets,
            environment=dict(PORT=str(port), MOCK_ECHO_CHAT_CONTENT="true", MOCK_ECHO_RESPONSES_CONTENT="true",
                             STREAM_HOLD_SECONDS="2"),
            volumes=[f"{HERE}:/lab:ro"] + (tls_mounts if name == "inspection" else []))
    # Read the private test key without making it world-readable.
    services["inspection"]["user"] = "0:0"
    services["codex-lb"]["entrypoint"] = ["python", "-B", "/lab/dmz_route.py", "pool"]
    networks = {"inside": {"internal": True}, "outside": {"internal": True}}
    if mode != "default":
        # Keep the fixed gateway and ACL identities outside Docker's dynamic range.
        networks["outside"]["ipam"] = {"config": [{"subnet": "192.0.2.0/24", "ip_range": "192.0.2.128/25"}]}
        services["gateway"]["networks"] = {"outside": {"ipv4_address": IPV4}}
        if not ipv4:
            services["gateway"]["networks"]["outside"]["aliases"] = [HOST, tls["DMZ_ADMIN_HOST"]]
        services["inspection"]["entrypoint"].append(mode)
        services["inspection"]["networks"] = {"inside": {}, "outside": {"ipv4_address": tls["DMZ_ALLOWED_PROXY_IPS"]}}
        services["bastion"] = dict(image=services["inspection"]["image"], entrypoint=["sleep", "1800"],
            networks={"outside": {"ipv4_address": tls["DMZ_ALLOWED_ADMIN_IPS"]}}, volumes=[trust, f"{HERE}:/lab:ro"])
        services["probe"] = dict(image=services["inspection"]["image"], networks=["outside"],
            entrypoint=["python", "-B", "/probe.py", "serve"], volumes=[f"{ROOT}/scripts/dmz_probe.py:/probe.py:ro"])
        admission = folder / "admission.conf"
        admission.write_text(render(tls, True))
        services["gateway"]["volumes"][-1] = f"{admission}:/etc/nginx/conf.d/default.conf:ro"
    return dict(services=services, networks=networks, volumes={"pgdata": {}})


def exercise(folder, mode):
    project = "dmz-route-" + secrets.token_hex(5)
    config = folder / "compose.json"
    model = prepare(folder, project, mode)
    lite = model["services"]["litellm"]
    remote = lite["environment"]["CODEX_LB_BASE_URL"]
    print("Testing origin:", remote, flush=True)
    config.write_text(json.dumps(model))
    config.chmod(0o600)

    def compose(*args, stdin=None):
        cmd = ["docker", "compose", "-p", project, "--env-file", os.devnull, "-f", config, *args]
        subprocess.run(cmd, check=True, text=True, input=stdin, timeout=240,
                       env=dict(os.environ, COMPOSE_PROGRESS="quiet"))

    def client(case):
        print("Testing:", case, flush=True)
        compose("exec", "-T", "inspection", "python", "-B", "/lab/dmz_route.py", case, remote,
                stdin=lite["environment"]["LITELLM_MASTER_KEY"])

    def verify_correlations():
        command = ["docker", "compose", "-p", project, "--env-file", os.devnull, "-f", config]
        raw = subprocess.check_output([*command, "exec", "-T", "inspection", "python", "-c",
            "import json,urllib.request; print(urllib.request.urlopen('http://codex-lb:2455/correlation').read().decode())"],
            text=True)
        received = {row["request_id"] for row in json.loads(raw)}
        rows = {}
        for service in ("gateway", "litellm"):
            container = subprocess.check_output([*command, "ps", "-q", service], text=True).strip()
            result = subprocess.run(["docker", "logs", container], capture_output=True, text=True, check=True)
            assert not result.stderr
            assert "statechat-dmz@example.test" not in result.stdout
            rows[service] = [json.loads(line) for line in result.stdout.splitlines()]
        completed = {row["request_id"] for row in rows["litellm"]
                     if row["event"]["action"] == "gateway_request_completed"}
        attempted = {row["request_id"] for row in rows["litellm"]
                     if row["event"]["action"] == "codex_lb_request"}
        boundary = {row["request_id"] for row in rows["gateway"]
                    if row["event"]["action"] == "dmz_api_access" and row["request_id"] in received}
        assert boundary and boundary <= completed & attempted
        print("OK: gateway → C → receiver correlation:", len(boundary), flush=True)

    up = ["up", "--no-build", "--pull", "never", "-d", "--wait", "--wait-timeout", "180"]
    try:
        compose(*up, "db", "redis", "nginx", "presidio-analyzer", "inspection", "gateway", "codex-lb",
                *(["probe", "bastion"] if mode != "default" else []))
        probe = (ROOT / "scripts/dmz_probe.py").read_text()
        if mode != "default":
            compose("run", "--rm", "--no-deps", "--pull", "never", "-T", "--entrypoint", "python",
                    "litellm", "-", "check", remote, stdin=probe)
            compose("stop", "probe")
            model["services"]["gateway"]["volumes"][-1] = f"{folder}/gateway.conf:/etc/nginx/conf.d/default.conf:ro"
            config.write_text(json.dumps(model))
            compose(*up, "gateway")
            for role in ("inspection", "bastion"):
                compose("exec", "-T", role, "python", "-B", "/lab/dmz_route.py", "acl", role, mode)
        # Same model, proxy settings and backend. Only the pool route changes.
        lite["environment"]["CODEX_LB_BASE_URL"] = "http://codex-lb:2455/v1"
        lite["networks"].append("outside")
        config.write_text(json.dumps(model))
        compose(*up, "litellm")
        client("local")
        lite["environment"]["CODEX_LB_BASE_URL"] = remote
        lite["networks"].remove("outside")
        config.write_text(json.dumps(model))
        compose(*up, "--force-recreate", "litellm")
        compose("exec", "-T", "litellm", "python", "-", "catalog", remote, stdin=probe)
        client("mask")
        client("failures")
        verify_correlations()
        compose("stop", "gateway")
        client("gateway-down")
        compose("start", "gateway")
        model["services"]["litellm"]["environment"]["PII_GUARDRAIL_MODE"] = "block"
        config.write_text(json.dumps(model))
        compose(*up, "--force-recreate", "litellm")
        client("block")
        compose("stop", "inspection")
        compose("exec", "-T", "litellm", "python", "-c", """
import httpx,os
with httpx.Client(trust_env=False,timeout=60) as client:
    r = client.post("http://nginx:4000/v1/responses",
        headers={"Authorization":"Bearer "+os.environ["LITELLM_MASTER_KEY"]},
        json={"input":"ready","model":"gpt-6-luna"})
    assert r.status_code >= 400
print("OK: inspection offline")
""")
    except subprocess.CalledProcessError:
        compose("ps", "-a", "--format", "{{.Service}}: {{.State}} {{.Health}}")
        for name in ("nginx", "litellm", "inspection", "gateway"):
            log = subprocess.check_output(["docker", "compose", "-p", project, "--env-file", os.devnull,
                                           "-f", config, "logs", "--tail", "150", name], text=True)
            print(name, [s for s in ("no live upstreams", "connect() failed", "could not be resolved",
                "ConnectionError", "CERTIFICATE_VERIFY_FAILED", "ProxyError", "BadGatewayError", "ConnectError",
                "TimeoutError", "Traceback", "POST /v1/", " 502 ", " 503 ", " 403 ") if s in log])
        raise
    finally:
        compose("down", "--volumes", "--timeout", "3")


def check_acl(role, mode):
    import ssl
    import httpx
    # Probe the internal targets of the two published ports with the external Host headers.
    with httpx.Client(verify=ssl.create_default_context(cafile="/tls/server.crt"), trust_env=False) as client:
        host, admin = (IPV4, IPV4) if mode == "ipv4" else (HOST, "admin.example.test")
        api, panel = f"https://{host}:8443", f"https://{admin}:9443"
        headers = {"Host": host + ":2455", "Authorization": "Bearer synthetic-pool-key"}
        assert client.get(api + "/v1/models", headers=headers).status_code == (200 if role == "inspection" else 403)
        assert client.get(api + "/health", headers=headers).status_code == 404
        assert client.get(panel + "/health", headers={"Host": admin}).status_code == (200 if role == "bastion" else 403)
        assert client.get(panel + "/v1/models", headers={"Host": admin}).status_code == 404
    print("OK: ACL", mode, role)


def check_client(case, remote):
    import time
    import httpx
    auth = {"Authorization": "Bearer " + sys.stdin.read()}
    email = "statechat-dmz@example.test"
    with httpx.Client(trust_env=False, timeout=90) as client:
        for _ in range(30):
            if client.get("http://nginx:4000/health/liveliness").status_code == 200:
                break
            time.sleep(1)
        else:
            raise AssertionError("A gateway not ready")
        def capture():
            data = client.get("http://codex-lb:2455/capture").json()
            assert not data["provider_saw_synthetic_marker"]
            seen = client.get("http://127.0.0.1:3128/counts").json()
            assert not seen.get("raw")
            return data["provider_requests"], seen

        def request(text, *, chat=False, model="gpt-6-luna", **params):
            from uuid import UUID
            url = "http://nginx:4000/v1/" + ("chat/completions" if chat else "responses")
            payload = {"messages": [{"role": "user", "content": text}]} if chat else {"input": text}
            result = client.post(url, headers={**auth, "X-Request-ID": "caller",
                                 "Request-ID": "caller"}, json=dict(payload, model=model, **params))
            uid = result.headers["X-Ru-LLM-Proxy-Request-ID"]
            assert UUID(uid).version == 4
            receipts = client.get("http://codex-lb:2455/correlation").json()
            matches = [row for row in receipts if row["request_id"] == uid]
            if result.status_code == 200:
                # Empty pre-delta responses can legitimately cause retries;
                # the case-specific checks below assert their exact counts.
                assert matches, (case, model, url, matches)
            assert all(row["duplicate"] is None for row in matches)
            return result

        def events(result):
            return [json.loads(line[5:]) for line in result.iter_lines()
                    if line.startswith("data:") and line[5:].strip() != "[DONE]"]

        if case in ("local", "mask"):
            catalog = client.get("http://nginx:4000/v1/models", headers=auth).raise_for_status().json()
            models = {item["id"] for item in catalog["data"] if item["id"].startswith("gpt-")}
            assert len(models) >= 7 and "gpt-6.3-astra" in models
            for model in sorted(models):
                for path in ("/v1/responses", "/v1/chat/completions"):
                    before, seen = capture()
                    result = request("ready", chat=path.endswith("completions"), model=model)
                    after, report = capture()
                    assert result.status_code == 200 and after == before + 1, (model, path, result.status_code)
                    assert report.get(path, 0) - seen.get(path, 0) == int(case == "mask"), (model, path)
            print("OK: GPT routes, Chat + Responses:", len(models), flush=True)

        start, counts = capture()
        if case == "block":
            assert request(email).status_code == 422
            assert request(email, chat=True, stream=True).status_code == 422
            assert capture() == (start, counts)
            assert request("ready").status_code == 200 and capture()[0] == start + 1
            print("OK: BLOCK before inspection and C; clean control reached C")
        elif case == "mask":
            import ssl
            with httpx.Client(proxy="http://127.0.0.1:3128", trust_env=False,
                              verify=ssl.create_default_context(cafile="/tls/lab.crt")) as proxied:
                assert proxied.get(remote + "/models").status_code == 401
            reply = request(email, chat=True)
            assert reply.status_code == 200, (reply.status_code, capture())
            assert reply.json()["choices"][0]["message"]["content"] == email
            reply = request("STOCK_BRIDGE_ECHO " + email, chat=True, tools=[
                {"type": "function", "function": {"name": "save", "parameters": {"type": "object"}}}])
            tool = reply.json()["choices"][0]["message"]["tool_calls"][0]["function"]
            assert tool["name"] == "save" and json.loads(tool["arguments"]) == {"values": [email]}
            first = request("STATEFUL_HISTORY " + email).json()
            assert first["output"][0]["content"][0]["text"] == email
            second = request("STATEFUL_HISTORY E9_FRAGMENTED_RESPONSE",
                             previous_response_id=first["id"], stream=True)
            chunks = events(second)
            assert "".join(item.get("delta", "") for item in chunks if item["type"] == "response.output_text.delta") == email
            assert chunks[-1]["type"] == "response.completed"
            assert chunks[-1]["response"]["output"][0]["content"][0]["text"] == email
            end, report = capture()
            assert end == start + 4 and report["masked"] >= 3 and report["masked_reply"] >= 3
            print("OK: MASK, tool arguments, history, fragmented SSE; 4/4 once")
        elif case == "gateway-down":
            failure = request("ready")
            assert failure.status_code >= 400 and capture()[0] == start
            print("OK: C offline", failure.status_code)
        elif case in ("local", "failures"):
            local = case == "local"
            if not local:
                assert request("INSPECT_DENY").status_code == 403 and capture()[0] == start
            control = Path("/tmp/control.json")
            results = []
            for code in (429, 500, 503):
                marker = "REQUEST_ID_PROVIDER_ERROR_" if code == 503 else "LOAD_UPSTREAM_FAIL_"
                before, seen = capture()
                reply = request(marker + str(code), chat=True)
                after, report = capture()
                through = report.get("/v1/chat/completions", 0) - seen.get("/v1/chat/completions", 0)
                print("provider / client / attempts / retry-after:", code, reply.status_code,
                      after - before, reply.headers.get("retry-after"), flush=True)
                assert reply.status_code == code and 1 <= after - before <= 4
                assert through == (0 if local else after - before)
                if code == 429 and not local:
                    assert report["retry_after"] - seen.get("retry_after", 0) == through
                results.append([code, after - before, reply.headers.get("retry-after")])

            def interrupt(text):
                before, seen = capture()
                try:
                    reply = request(text, stream=True)
                    items = events(reply) if reply.status_code == 200 else []
                    if reply.status_code == 200:
                        assert items and items[-1].get("type") in ("response.failed", "error")
                        assert not any(item.get("type") == "response.completed" for item in items)
                    print(text, reply.status_code, [item.get("type") for item in items], flush=True)
                except httpx.RemoteProtocolError:
                    print(text, "transport closed")
                after, report = capture()
                through = report.get("/v1/responses", 0) - seen.get("/v1/responses", 0)
                print("attempts / inspected:", after - before, through, flush=True)
                assert through == (0 if local else after - before)
                return after - before

            assert interrupt("LOAD_UPSTREAM_FAIL_STREAM_DISCONNECT") == 1
            results.append(interrupt("EMPTY_BEFORE_DELTA"))
            if local:
                assert capture()[1] == counts
                control.write_text(json.dumps(results))
                return
            assert results == json.loads(control.read_text())
            early = interrupt("INSPECT_CUT")
            late = interrupt("INSPECT_LATE")
            assert 1 <= early <= 4 and early == results[-1]
            assert late == 1 and capture()[1]["cut"] == early + late
            before, _ = capture()
            with client.stream("POST", "http://nginx:4000/v1/responses", headers=auth,
                               json=dict(model="gpt-6-luna", input="ready", stream=True)) as stream:
                assert stream.status_code == 200
                assert next(line for line in stream.iter_lines() if line.startswith("data:"))
            time.sleep(3)
            assert capture()[0] == before + 1
            print("OK: inspection refusal, incomplete SSE, cancellation, no replay of started stream")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        for mode in ("default", "ipv4", "fqdn-2455"):
            with tempfile.TemporaryDirectory(prefix="dmz-route-") as temp:
                exercise(Path(temp), mode)
    elif sys.argv[1] == "pool":
        pool()
    elif sys.argv[1] == "acl":
        check_acl(sys.argv[2], sys.argv[3])
    else:
        check_client(sys.argv[1], sys.argv[2])
