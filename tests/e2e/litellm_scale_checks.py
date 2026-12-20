"""Exercise drained scale-down on the production gateways with real Docker DNS."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen
import uuid


class Replica(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def respond(self, body, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assert self.path == "/health/liveliness"
        self.respond(b"{}")

    def do_POST(self):
        assert self.path == "/v1/chat/completions"
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        print("accepted", data["number"], flush=True)
        if data["stream"]:
            self.respond(b"data: [DONE]\n\n", "text/event-stream")
        else:
            self.respond(b'{"ok":true}')


def client():
    def request(number):
        payload = json.dumps({"number": number, "stream": bool(number % 2)}).encode()
        req = Request("http://nginx/v1/chat/completions", payload, {"Content-Type": "application/json"})
        with urlopen(req, timeout=8) as response:
            assert response.status == 200 and "X-LiteLLM-Peer" not in response.headers
            assert response.read() == (b"data: [DONE]\n\n" if number % 2 else b'{"ok":true}')

    request(0)
    request(1)
    with ThreadPoolExecutor(max_workers=6) as executor:
        list(executor.map(request, range(2, 8)))
    with socket.socket() as sock:
        sock.settimeout(2)
        assert sock.connect_ex(("nginx", 4001)) != 0, "readiness listener exposed to other containers"


def check(role, cycles, directory):
    from ner_test_support import ROOT, docker, check_internal_network
    sys.path.insert(0, str(ROOT / "scripts"))
    import litellm_pool as pool
    import node_bundle
    from node_config import NodeConfiguration

    def output(*args):
        return docker(*args, capture_output=True, text=True, timeout=45).stdout

    network = "ru-ner-scale-" + uuid.uuid4().hex[:12]
    gateway = network + "-nginx"
    names = [network + "-" + str(i) for i in range(3)]
    active = []
    fixture = f"{Path(__file__).resolve()}:/fixture.py:ro"

    def start(name, service, *args):
        output("run", "-d", "--network", network, "--network-alias", service,
               "--name", name, "--label", f"com.docker.compose.service={service}", *args)
        active.append(name)

    def add_replica(name):
        start(name, "litellm", "-v", fixture, "python:3.12-slim", "python", "/fixture.py", "--serve")

    def containers(deadline=None):
        timeout = 30 if deadline is None else max(0, deadline - time.monotonic())
        result = docker("inspect", *active, capture_output=True, text=True, timeout=timeout)
        return json.loads(result.stdout)

    def peers():
        return {item["NetworkSettings"]["Networks"][network]["IPAddress"] + ":4000"
                for item in containers() if item["Name"] != "/" + gateway}

    def warm_up():
        wanted = peers()
        seen = set()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            peer = pool._probe(gateway, deadline)
            if peer:
                seen.add(peer + ":4000")
            if wanted <= seen:
                return wanted
            time.sleep(0.1)
        raise AssertionError("Did not observe every replica before scale-down")

    def records():
        calls = [line for name in active if name != gateway for line in output("logs", name).splitlines()
                 if line.startswith("accepted ")]
        routes = [line for line in output("logs", gateway).splitlines() if line.startswith("attempt POST ")]
        return calls, routes

    def shrink(removed, cycle):
        before = warm_up()
        time.sleep((cycle % 5) * 0.15)  # vary deletion relative to resolver refresh
        output("rm", "-f", removed)
        active.remove(removed)
        expected = peers()
        assert len(expected) + 1 == len(before) and expected < before
        calls, routes = records()
        started = time.monotonic()
        pool.wait_for_pool(containers, len(before), len(expected), 45)
        elapsed = round(time.monotonic() - started, 2)
        output("exec", names[0], "python", "/fixture.py", "--client")
        after_calls, after_routes = records()
        assert sorted(after_calls) == sorted(calls + [f"accepted {n}" for n in range(8)])
        new = after_routes[len(routes):]
        # One upstream attempt per POST, including any hidden failure before a 200.
        assert len(new) == 8 and all(line in {f"attempt POST 200 {ip} 200" for ip in expected} for line in new)
        print(f"{role} {cycle} {len(before)}->{len(expected)} ready={elapsed}s 8 POSTs, 8 single attempts", flush=True)

    config = ROOT / "nginx/conf.d"
    default = config / "production.conf"
    if role == "primary":
        default = directory / "primary.conf"
        node = NodeConfiguration(("192.0.2.1/32",), "http://192.0.2.2:5001")
        default.write_bytes(node_bundle.render(ROOT, role, node))
    trace = directory / "attempts.conf"
    trace.write_text("log_format attempts 'attempt $request_method $status $upstream_addr $upstream_status';\n"
                     "access_log /dev/stdout attempts;\n")
    output("network", "create", "--internal", network)
    try:
        check_internal_network(network)
        add_replica(names[0])
        add_replica(names[1])
        start(gateway, "nginx", "-v", f"{default}:/etc/nginx/conf.d/default.conf:ro",
              "-v", f"{trace}:/etc/nginx/conf.d/attempts.conf:ro",
              "-v", f"{config}/triton.conf:/etc/nginx/conf.d/triton.conf:ro",
              "-v", f"{config}/litellm-readiness.conf:/etc/nginx/conf.d/litellm-readiness.conf:ro",
              "nginx:1.27-alpine")
        warm_up()
        for cycle in range(cycles):
            add_replica(names[2])
            shrink(names[2], cycle)
        shrink(names[1], cycles)
    finally:
        subprocess.run(["docker", "rm", "-f", gateway, *names], capture_output=True, timeout=30)
        output("network", "rm", network)


if __name__ == "__main__":
    if "--serve" in sys.argv:
        ThreadingHTTPServer(("0.0.0.0", 4000), Replica).serve_forever()
    elif "--client" in sys.argv:
        client()
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("--cycles", type=int, default=1, help="2 -> 3 -> 2 cycles per gateway")
        args = parser.parse_args()
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("single", "primary"):
                check(name, args.cycles, Path(tmp))
