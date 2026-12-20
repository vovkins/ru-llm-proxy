"""Isolated, offline rehearsal using local images and synthetic data only."""
import json
import os
import shlex
import shutil
import secrets
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from dmz_common import DB, POOL, Stack, run
from dmz_transfer import export_pool, restore_pool
from dmz_server import IMAGES, check_postgres, check_tls, render


SYNTHETIC_POOL = """
import http.server, signal, sys
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
class Handler(http.server.BaseHTTPRequestHandler):
    count = 0
    def do_POST(self):
        Handler.count += 1
        status = int(self.rfile.read(int(self.headers['Content-Length'])))
        self.send_response(status)
        if status == 307:
            self.send_header('Location', 'https://invalid.example.org/')
        self.send_header('Retry-After', '7')
        self.send_header('X-Lab-Count', str(Handler.count))
        self.end_headers()
http.server.HTTPServer(('0.0.0.0',2455), Handler).serve_forever()
"""


class Lab(Stack):
    def __init__(self, folder, role, token, tls):
        self.project = f"dmz-lab-{token[:10]}-{role}"
        self.folder = folder
        self.env = dict(os.environ, DMZ_DB_PASSWORD=secrets.token_urlsafe(30), **tls)
        self.journal = SimpleNamespace(info={"transfer": token}, phase="new")
        self.journal.save = lambda phase, **values: self.journal.info.update(values)
        self.file = folder / (role + ".json")
        self.command = ["docker", "compose", "-p", self.project, "--env-file", os.devnull, "-f", str(self.file)]
        result = run("docker", "compose", "--env-file", os.devnull, "-f", "docker-compose.dmz.yml",
                     "--profile", "admission", "config", "--format", "json", env=self.env)
        model = json.loads(result)
        self.services = model["services"]
        for name in ("networks", "volumes"):
            for item in model[name].values():
                item.pop("name", None)
        for network in model["networks"].values():
            network["internal"] = True
        model["name"] = self.project
        # No host ports, real tokens, external traffic, restart policies or global tags.
        for item in self.services.values():
            item.pop("ports", None)
            item["restart"] = "no"
        self.services[DB]["image"] = os.getenv("LAB_DB_IMAGE", "postgres:16-alpine")
        for key in ("probe", POOL):
            self.services[key]["image"] = os.getenv("LAB_POOL_IMAGE", "ru-llm-proxy-codex-lb:latest")
        self.services[POOL]["entrypoint"] = ["python", "-c", SYNTHETIC_POOL]
        self.services[POOL].pop("healthcheck")
        self.services["probe"].pop("profiles", None)
        for mount in self.services["nginx"]["volumes"]:
            if mount["target"].endswith("default.conf"):
                mount["source"] = str(folder / "nginx.conf")
        self.file.write_text(json.dumps(model))

    def seed(self):
        self.up(DB)
        self.sql("CREATE TABLE accounts(id int); INSERT INTO accounts VALUES (1);"
                 "CREATE TABLE api_keys(id int); INSERT INTO api_keys VALUES (1);"
                 "CREATE TABLE dashboard_settings(api_key_auth_enabled bool);"
                 "INSERT INTO dashboard_settings VALUES (true)")
        self.up(POOL)
        self.key("initial")

    def key(self, value=None):
        code = "from pathlib import Path; key=Path('/var/lib/codex-lb/encryption.key'); "
        code += f"key.write_text({value!r})" if value else "print(key.read_text())"
        return self.compose("exec", "-T", POOL, "python", "-c", code)

    def cleanup(self):
        if self.project.startswith("dmz-lab-") and self.file.parent == self.folder:
            self.compose("down", "--volumes", "--remove-orphans", "--timeout", "2")


def check_bundle(folder, config):
    # Run in a clean directory containing only the paths named in the runbook.
    bundle = folder / "bundle"
    archive = next(line for line in (ROOT / "docs/dmz.md").read_text().splitlines()
                   if line.startswith("git archive -o dmz-files.tar HEAD "))
    for path in shlex.split(archive)[5:]:
        if Path(path).is_absolute() or ".." in Path(path).parts:
            raise ValueError("Unexpected bundle path")
        (bundle / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, bundle / path)
    env = dict(config, DMZ_TRANSFER_DIR=folder / "handoff")
    for key, image in IMAGES.items():
        env[key] = run("docker", "image", "inspect", "--format", "{{.Id}}", image)
    (bundle / ".env.dmz").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    run("make", "-C", str(bundle), "dmz", "ACTION=status")
    run(sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
        "from dmz_server import Server; Server().validate()", str(bundle / "scripts"))
    check_postgres(IMAGES["DMZ_POSTGRES_ID"])


def rehearse(folder):
    cert, key = folder / "cert.pem", folder / "key.pem"
    run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-keyout", str(key), "-out", str(cert), "-subj", "/CN=nginx",
        "-addext", "subjectAltName=DNS:nginx,DNS:pool.example.org,DNS:admin.example.org")
    config = dict(DMZ_API_HOST="pool.example.org", DMZ_ADMIN_HOST="admin.example.org",
                  DMZ_API_BIND_IP="192.0.2.40", DMZ_ADMIN_BIND_IP="192.0.2.41",
                  DMZ_ALLOWED_PROXY_IPS="172.16.0.0/12,192.168.0.0/16,10.0.0.0/8",
                  DMZ_ALLOWED_ADMIN_IPS="192.0.2.6/32",
                  DMZ_TLS_CERT_FILE=str(cert), DMZ_TLS_KEY_FILE=str(key), DMZ_CA_FILE=str(cert))
    check_tls(config)
    if os.getenv("LAB_CHECK_BUNDLE") == "1":
        check_bundle(folder, config)
    conf = folder / "nginx.conf"
    conf.write_text(render(config, True))
    token = secrets.token_hex(16)
    source, target, reverse = (Lab(folder, role, token, config) for role in ("a", "c", "return"))
    try:
        print("C: isolated TLS admission", flush=True)
        target.up("probe", "nginx")
        target.compose("exec", "-T", "probe", "python", "-c", """
import sys, httpx, ssl
sys.path.insert(0, '/')
from probe import probe
ctx = ssl.create_default_context(cadata=sys.stdin.read())
with httpx.Client(verify=ctx, headers={'host':'pool.example.org'}, trust_env=False) as client:
    probe(client, 'https://nginx:8443/v1')
    assert client.post('https://nginx:8443/v1/responses', json={},
                       headers={'Authorization': 'Bearer synthetic'}).status_code == 403
    assert client.get('https://nginx:8443/metrics').status_code == 404
    assert client.get('https://nginx:8443/').status_code == 404
    assert client.get('https://nginx:9443/', headers={'host':'admin.example.org'}).status_code == 403
""", data=cert.read_bytes())
        target.compose("rm", "--stop", "--force", "probe", "nginx")
        print("A: stopped-pool export", flush=True)
        source.seed()
        source.stop_pool()
        digest = export_pool(source, "to-c")
        print("C: fresh DB + volume", flush=True)
        restore_pool(target, "to-c", digest)
        target.up(POOL)
        assert target.key() == "initial"
        target.sql("INSERT INTO accounts VALUES (2)")
        target.key("current")
        conf.write_text(render(config, False))
        target.up("nginx")
        target.compose("exec", "-T", POOL, "python", "-c", """
import sys, ssl, httpx
with httpx.Client(verify=ssl.create_default_context(cadata=sys.stdin.read()),
                  headers={'host':'pool.example.org'}, trust_env=False) as client:
    assert client.get('https://nginx:8443/v1/models').status_code == 401
    assert client.get('https://nginx:8443/api/accounts').status_code == 404
    assert client.get('https://nginx:8443/v1/responses').status_code == 405
    for n, status in enumerate((429,503,500), start=1):
        result = client.post('https://nginx:8443/v1/responses', content=str(status),
                             headers={'Authorization':'Bearer synthetic'})
        assert result.status_code == status and result.headers['retry-after'] == '7'
        assert result.headers['x-lab-count'] == str(n)
    result = client.post('https://nginx:8443/v1/chat/completions', content='307',
                         headers={'Authorization':'Bearer synthetic'})
    assert result.status_code == 502 and 'location' not in result.headers
""", data=cert.read_bytes())
        target.stop_pool()
        print("C -> A: transfer changed state, preserving original volumes", flush=True)
        digest = export_pool(target, "to-a")
        restore_pool(reverse, "to-a", digest)
        reverse.up(POOL)
        assert reverse.key() == "current" and reverse.inventory() == "2|1|t"
        assert source.inventory() == "1|1|t"
    finally:
        for lab in (source, target, reverse):
            lab.cleanup()
    print("OK: TLS, SSE, ACL, PostgreSQL, volume, reverse transfer")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="dmz-lab-") as tmp:
        rehearse(Path(tmp))
