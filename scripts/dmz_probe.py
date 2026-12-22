"""Self-contained synthetic admission probe; also executed via stdin inside LiteLLM."""
import gzip
import http.server
import ipaddress
import json
import os
import secrets
import ssl
import sys
import time
import urllib.parse
import urllib.request


DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DMZ_FQDN = rf"(?:{DNS_LABEL}\.)+[a-z][a-z0-9-]{{0,61}}[a-z0-9]"


def check(condition):
    if not condition:
        raise ValueError("DMZ response mismatch")


class Probe(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        try:
            check(self.path == "/v1/responses" and "Authorization" not in self.headers)
            size = int(self.headers["Content-Length"])
            check(0 < size < 2**21)
            value = json.loads(self.rfile.read(size))
            check(value["model"] == "dmz-check" and value["tools"][0]["name"] == "ping")
            nonce = value["input"]
            check(isinstance(nonce, str) and len(nonce) == 32 and nonce.isalnum())
            check(value["instructions"] == "x" * 1048576)
        except (TypeError, KeyError, ValueError, IndexError):
            self.send_error(400)
            return
        self.send_response(200)
        if value.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(f"data: {nonce}\n\n".encode())
            self.wfile.flush()
            time.sleep(2)
            self.wfile.write(f"data: DMZ-LATE-{nonce}\n\ndata: [DONE]\n\n".encode())
        else:
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(gzip.compress(json.dumps({"nonce": nonce}).encode()))


def serve():
    class Server(http.server.ThreadingHTTPServer):
        def get_request(self):
            conn, addr = super().get_request()
            conn.settimeout(15)
            return conn, addr

        def handle_error(self, request, client_address):
            pass  # The cancellation case deliberately disconnects.

    with Server(("0.0.0.0", 2455), Probe) as server:
        server.timeout = 1
        end = time.monotonic() + 1800
        while time.monotonic() < end:
            server.handle_request()


def probe(client, url):
    payload = {"model": "dmz-check", "input": secrets.token_hex(16), "instructions": "x" * 1048576,
               "tools": [{"type": "function", "name": "ping", "parameters": {"type": "object"}}]}
    response = client.post(url + "/responses", json=payload)
    check(response.status_code == 200 and response.json() == {"nonce": payload["input"]})
    payload["stream"] = True
    for abort in (False, True):
        nonce = payload["input"] = secrets.token_hex(16)
        with client.stream("POST", url + "/responses", json=payload) as stream:
            check(stream.status_code == 200 and "text/event-stream" in stream.headers["content-type"])
            events = (line for line in stream.iter_lines() if line)
            check(next(events) == "data: " + nonce)
            first = time.monotonic()
            if not abort:
                check(next(events) == "data: DMZ-LATE-" + nonce)
                check(time.monotonic() - first >= 1 and next(events) == "data: [DONE]")


def bypasses_inspection(url, no_proxy):
    """Shared by the stdlib-only operator CLI and the standalone probe on A."""
    endpoint = urllib.parse.urlsplit(url)
    host, port = endpoint.hostname, endpoint.port or 443
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for rule in map(str.strip, no_proxy.split(",")):
        if not rule:
            continue
        if "*" in rule:
            return True
        if "://" in rule:
            # HTTPX treats URL entries as origin patterns, not literal hostnames.
            try:
                pattern = urllib.parse.urlsplit(rule)
                match_port = pattern.port
            except ValueError:
                return True
            if pattern.scheme not in ("https", "all"):
                continue
            if pattern.scheme == "https" and match_port == 443:
                match_port = None  # HTTPX normalizes away an explicit default port.
            if pattern.hostname in (None, host) and match_port in (None, port):
                return True
        elif "/" in rule:
            try:
                network = ipaddress.ip_network(rule, strict=False)
            except ValueError:
                return True
            if address is not None and address in network:
                return True
        elif urllib.request.proxy_bypass_environment(f"{host}:{port}", {"no": rule}):
            return True
    return False


def remote(action, url):
    import httpx
    proxy = os.environ["HTTPS_PROXY"]
    check(proxy and proxy == os.environ["https_proxy"])
    check(not bypasses_inspection(url, urllib.request.getproxies_environment().get("no", "")))
    # Use the replica's proxy mounts like the upstream pool. An explicit proxy
    # would ignore NO_PROXY. Refuse the default (direct) transport before any I/O.
    with httpx.Client(trust_env=True, verify=ssl.create_default_context(), follow_redirects=False, timeout=30) as client:
        check(client._transport_for_url(httpx.URL(url)) is not client._transport)
        if action == "check":
            probe(client, url)
        else:
            check(action == "catalog")
            # Verify that unauthenticated access is actually denied.
            check(client.get(url + "/models").status_code in (401, 403))
            auth = {"Authorization": "Bearer " + os.environ["CODEX_LB_API_KEY"]}
            response = client.get(url + "/models", headers=auth)
            check(response.status_code == 200 and response.json()["data"])


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve()
    else:
        remote(*sys.argv[1:])
