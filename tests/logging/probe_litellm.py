"""Local offline smoke test using the real LiteLLM CLI and a loopback provider."""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from uuid import UUID


class Provider(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.dumps({"error": {"message": "PRIVATE_PROVIDER", "type": "invalid_request_error"}}).encode()
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def run(workers: int = 1) -> None:
    key = "sk-" + secrets.token_hex(32)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider, tempfile.TemporaryDirectory() as work:
        threading.Thread(target=provider.serve_forever, daemon=True).start()
        env = dict(PATH=os.environ["PATH"], LITELLM_MASTER_KEY=key, LOG_LEVEL="DEBUG",
                   LITELLM_OFFLINE_MODE="true", LITELLM_LOCAL_MODEL_COST_MAP="True",
                   LITELLM_DISABLE_LATEST_RELEASE_CHECK="true", OPENAI_API_KEY="sk-PRIVATE_API")
        env["TMPDIR"] = work
        config = os.path.join(work, "config.yaml")
        with open(config, "w") as stream:
            json.dump({
                "model_list": [{"model_name": "gpt-4o-mini", "litellm_params": {
                    "model": "openai/gpt-4o-mini", "api_base": f"http://127.0.0.1:{provider.server_port}/v1",
                }}],
                "litellm_settings": {"callbacks": ["prometheus"], "require_auth_for_metrics_endpoint": False},
            }, stream)
        command = [sys.executable, "-m", "litellm_guardrails.server", "--host", "127.0.0.1",
                   "--num_workers", str(workers), "--port", str(port), "--config", config]
        if workers > 1:
            command.extend(["--timeout_worker_healthcheck", "60"])
        proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        output = []
        thread = threading.Thread(target=output.extend, args=(proc.stdout,))
        thread.start()
        ids = set()
        try:
            for _ in range(600):
                if proc.poll() is not None:
                    raise AssertionError("CLI startup failed")
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                    conn.request("GET", "/health/liveliness?q=PRIVATE_QUERY")
                    response = conn.getresponse()
                    response.read()
                    assert response.status == 200
                    break
                except ConnectionRefusedError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("LiteLLM readiness")
            for _ in range(120):
                conn.request("GET", "/metrics/")
                response = conn.getresponse()
                body = response.read().decode()
                assert response.status == 200
                samples = {line.split()[0]: float(line.split()[1]) for line in body.splitlines()
                           if line.startswith("ru_llm_logging_")}
                if samples.get('ru_llm_logging_queue_capacity{service="litellm"}') == workers * 512:
                    break
                time.sleep(0.25)
            else:
                raise AssertionError(f"Missing worker metrics: {samples}")
            assert samples['ru_llm_logging_queue_size{service="litellm"}'] >= 0
            for reason in ("write", "serialization", "queue_full"):
                assert samples[f'ru_llm_logging_dropped_total{{reason="{reason}",service="litellm"}}'] == 0
            for token in ("", key):
                conn.request("POST", "/v1/chat/completions",
                             json.dumps({"model": "gpt-4o-mini",
                                         "messages": [{"role": "user", "content": "PRIVATE_PROMPT"}]}),
                             {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                              "X-LiteLLM-Call-Id": "PRIVATE_SPOOF", "User-Agent": "PRIVATE_CLIENT"})
                response = conn.getresponse()
                response.read()
                assert 400 <= response.status < 500, response.status
                uid = response.getheader("X-Ru-Llm-Proxy-Request-Id")
                assert UUID(uid).version == 4
                if token:
                    assert response.getheader("X-LiteLLM-Call-Id") == uid
                ids.add(uid)
        finally:
            proc.terminate()
            proc.wait(timeout=30)
            thread.join(timeout=3)
            provider.shutdown()
        assert len(ids) == 2
        assert not any(b"PRIVATE" in line or key.encode() in line or b"127.0.0.1" in line for line in output)
        events = [json.loads(line) for line in output]
        completed = [e["request_id"] for e in events if e["event"]["action"] == "gateway_request_completed"]
        assert all(completed.count(uid) == 1 for uid in ids)
        print(f"Verified {len(events)} JSON lines, {len(completed)} HTTP completions")


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
