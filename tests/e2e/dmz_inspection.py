"""Test-only inspection peer for a single .test origin, never a general proxy."""
import collections
import http.client
import http.server
import ssl
import threading
from contextlib import contextmanager


HOST = "pool.example.test"


class Inspection(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_CONNECT(self):
        if self.path != HOST + ":443":
            self.send_error(403)
            return
        self.send_response_only(200)
        self.end_headers()
        with self.server.tls.wrap_socket(self.connection, server_side=True) as conn:
            conn.settimeout(30)
            Inspected(conn, self.client_address, self.server)


class Inspected(Inspection):
    def do_CONNECT(self):
        self.send_error(403)

    def do_GET(self):
        if self.path not in ("/v1/models", "/v1/chat/completions", "/v1/responses"):
            self.send_error(403)
            return
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 2**21 or "Transfer-Encoding" in self.headers:
            self.send_error(400)
            return
        body = self.rfile.read(size)
        seen = self.server.seen
        seen[self.path] += 1
        if b"dmz-check" in body and b"ping" in body and size > 1048576:
            seen["admission"] += 1
        if b"@example.test" in body:
            seen["raw"] += 1
        if b"<EMAIL_ADDRESS_" in body:
            seen["masked"] += 1
        if self.server.deny:
            self.send_error(403)
            return
        headers = {k: self.headers[k] for k in ("Content-Type", "Authorization") if k in self.headers}
        headers["Host"] = HOST
        upstream = http.client.HTTPSConnection("127.0.0.1", context=self.server.trust, timeout=30)
        try:
            upstream.request(self.command, self.path, body, headers)
            reply = upstream.getresponse()
            seen[reply.status] += 1
            self.send_response(reply.status)
            for key in ("Content-Type", "Content-Encoding", "Retry-After"):
                if reply.getheader(key):
                    self.send_header(key, reply.getheader(key))
            self.end_headers()
            for line in reply:
                if b"DMZ-LATE-" in line:
                    seen["late"] += 1
                if b"@example.test" in line:
                    seen["raw"] += 1
                self.wfile.write(line)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            seen["closed"] += 1
        finally:
            upstream.close()

    do_POST = do_GET


@contextmanager
def serving(address, handler, **attrs):
    with http.server.ThreadingHTTPServer(address, handler) as server:
        vars(server).update(attrs)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server
        finally:
            server.shutdown()


def inspector(bridge, cert, key):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert, key)
    return serving((bridge, 3128), Inspection, tls=tls, trust=ssl.create_default_context(cafile=cert),
                   seen=collections.Counter(), deny=False)
