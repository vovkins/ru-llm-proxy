"""Disposable real Nginx C: check both container streams before any collector."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))


def backend():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps({"request_id": self.headers.get("X-Request-ID"),
                               "duplicate": self.headers.get("Request-ID")}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

    ThreadingHTTPServer(("0.0.0.0", 2455), Handler).serve_forever()


def main():
    from dmz_server import render

    prefix = "dmz-logging-" + uuid4().hex[:12]
    network, pool, gateway = prefix, prefix + "-pool", prefix + "-gateway"
    marker = "SYNTHETIC_PRIVATE_LOG_MARKER"

    def docker(*args, check=True):
        return subprocess.run(["docker", *map(str, args)], capture_output=True, text=True,
                              timeout=60, check=check)

    with tempfile.TemporaryDirectory(prefix=prefix + "-", dir=os.getenv("TMPDIR")) as directory:
        folder = Path(directory)
        cert, key = folder / "server.crt", folder / "server.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=gateway", "-addext", "subjectAltName=DNS:gateway",
                        "-keyout", str(key), "-out", str(cert)], capture_output=True, check=True)
        settings = dict(DMZ_API_HOST="pool.example.test", DMZ_ADMIN_HOST="admin.example.test",
                        DMZ_API_BIND_IP="192.0.2.40", DMZ_ADMIN_BIND_IP="192.0.2.41",
                        DMZ_ALLOWED_PROXY_IPS="172.16.0.0/12,192.168.0.0/16,10.0.0.0/8",
                        DMZ_ALLOWED_ADMIN_IPS="192.0.2.6")
        conf = folder / "gateway.conf"

        def start(text):
            conf.write_text(text)
            docker("run", "-d", "--name", gateway, "--network", network, "--network-alias", "gateway",
                   "--entrypoint", "sh",
                   "-v", f"{ROOT}/nginx/nginx.conf:/etc/nginx/nginx.conf:ro",
                   "-v", f"{ROOT}/nginx/start.sh:/etc/nginx/start.sh:ro",
                   "-v", f"{conf}:/etc/nginx/conf.d/default.conf:ro",
                   "-v", f"{cert}:/tls/server.crt:ro", "-v", f"{key}:/tls/server.key:ro",
                   "nginx:1.27-alpine", "/etc/nginx/start.sh")

        def request(port, host, path, uid):
            script = """
import http.client,json,ssl,sys,time
port,host,path,uid,marker=sys.argv[1:]
for attempt in range(50):
    try:
        conn=http.client.HTTPSConnection('gateway',int(port),
            context=ssl.create_default_context(cafile='/fixtures/server.crt'),timeout=3)
        conn.request('POST' if path.startswith('/v1/') else 'GET',path,
            body=marker,headers={'Host':host,'Authorization':'Bearer '+marker,
                'X-Request-ID':uid,'Request-ID':marker,'X-Private':marker})
        response=conn.getresponse()
        body=response.read()
        print(json.dumps({'status':response.status,
                          'body':json.loads(body) if response.status==200 else None}))
        conn.close()
        break
    except (OSError,http.client.HTTPException):
        if attempt==49: raise
        time.sleep(.1)
"""
            result = docker("exec", pool, "python", "-c", script, port, host, path, uid, marker)
            return json.loads(result.stdout)

        def logs(expected):
            docker("stop", "-t", "2", gateway)
            result = docker("logs", gateway)
            assert not result.stderr, "Native stderr escaped the safe Nginx launcher"
            assert marker not in result.stdout
            assert "192.0.2.6" not in result.stdout and "client:" not in result.stdout
            rows = list(map(json.loads, result.stdout.splitlines()))
            assert len(rows) == len(expected), (rows, expected)
            for row, (action, status, uid, reason) in zip(rows, expected):
                assert row["event"]["action"] == action
                assert row["http"]["response"]["status_code"] == status
                assert row["error"]["type"] == reason
                if uid:
                    assert row["request_id"] == uid
            docker("rm", gateway)

        try:
            docker("network", "create", "--internal", network)
            docker("run", "-d", "--name", pool, "--network", network, "--network-alias", "codex-lb",
                   "-v", f"{ROOT}:/workspace:ro", "-v", f"{folder}:/fixtures:ro",
                   "python:3.12-slim", "python", "/workspace/tests/e2e/check_dmz_logging.py", "backend")
            start(render(settings, False))
            expected = []
            for path in ("/v1/responses", "/v1/chat/completions"):
                uid = str(uuid4())
                reply = request(8443, settings["DMZ_API_HOST"], path + "?private=" + marker, uid)
                assert reply == {"status": 200, "body": {"request_id": uid, "duplicate": None}}
                expected.append(("dmz_api_access", 200, uid, ""))
            assert request(9443, settings["DMZ_ADMIN_HOST"], "/?private=" + marker, marker)["status"] == 403
            expected.append(("dmz_admin_access", 403, None, "access_denied"))
            logs(expected)

            # API ACL denial is independent of panel ACL; invalid IDs are never logged.
            denied = {**settings, "DMZ_ALLOWED_PROXY_IPS": "192.0.2.5"}
            start(render(denied, False))
            assert request(8443, settings["DMZ_API_HOST"], "/v1/responses?private=" + marker, marker)["status"] == 403
            logs([("dmz_api_access", 403, None, "access_denied")])

            # Leave the receiver alive for TLS requests but send both gateways to a dead port.
            allowed = {**settings, "DMZ_ALLOWED_ADMIN_IPS": settings["DMZ_ALLOWED_PROXY_IPS"]}
            start(render(allowed, False))
            assert request(9443, settings["DMZ_ADMIN_HOST"], "/?private=" + marker, marker)["status"] == 200
            logs([("dmz_admin_access", 200, None, "")])
            start(render(allowed, False).replace(":2455", ":2456"))
            expected = []
            for port, host, path, action in (
                (8443, settings["DMZ_API_HOST"], "/v1/responses", "dmz_api_access"),
                (9443, settings["DMZ_ADMIN_HOST"], "/", "dmz_admin_access"),
            ):
                uid = str(uuid4())
                assert request(port, host, path + "?private=" + marker, uid)["status"] == 502
                expected.append((action, 502, uid if port == 8443 else None, "upstream_unavailable"))
            logs(expected)

            start(marker + ";")
            for _ in range(50):
                if docker("inspect", "-f", "{{.State.Running}}", gateway).stdout.strip() == "false":
                    break
                time.sleep(.1)
            result = docker("logs", gateway)
            assert not result.stderr and marker not in result.stdout
            row, = map(json.loads, result.stdout.splitlines())
            assert row["event"]["action"] == "application_start_failed"
            assert row["error"]["type"] == "configuration_error"
            print("Verified Nginx C: API correlation, ACLs, upstream failures and safe startup output")
        finally:
            docker("rm", "-f", gateway, pool, check=False)
            docker("network", "rm", network, check=False)


if __name__ == "__main__":
    backend() if sys.argv[1:] == ["backend"] else main()
