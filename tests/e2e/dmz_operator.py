"""Black-box operator drill on a disposable GitHub runner. No imports from scripts/."""
import hashlib
import json
import os
import secrets
import select
import shlex
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from dmz_inspection import HOST, inspector, serving
from mock_openai_upstream import Handler


ROOT = Path(__file__).resolve().parents[2]
PROJECT = "operator-lab"
POOL = "dmz-codex-lb:1.25.0-beta.9"
IMAGES = {"DMZ_POOL_ID": POOL, "DMZ_NGINX_ID": "nginx:1.27-alpine", "DMZ_POSTGRES_ID": "dmz-postgres:16"}
EXTENDED = "litellm-presidio-codex-lb"
BASELINE = "98daaac22b35f623515ad9caac89bac7e338c154"  # v0.8.0


def pool_observation():
    """Classify live connections on the test pool, without publishing endpoints."""
    peers = {}
    pool_id = None
    for role in ("litellm", "nginx", "codex-lb"):
        ids = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
                     "--filter", "label=com.docker.compose.service=" + role).split()
        if not ids:
            continue
        if role == "codex-lb":
            pool_id, = ids
        addresses = docker("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}", *ids)
        peers.update({address: role for address in addresses.split()})
    if not pool_id:
        return
    counts = docker("exec", "-i", pool_id, "python", "-c", """
from collections import Counter
from pathlib import Path
import ipaddress, json, sys
peers, counts = json.load(sys.stdin), Counter()
for table in Path('/proc/net').glob('tcp*'):
    for line in table.read_text().splitlines()[1:]:
        row = line.split()
        if row[1].endswith(':0997') and row[3] == '01':
            raw = bytes.fromhex(row[2].split(':')[0])
            addr = ipaddress.ip_address(b''.join(raw[i:i+4][::-1] for i in range(0,len(raw),4)))
            addr = getattr(addr, 'ipv4_mapped', None) or addr
            counts['loopback' if addr.is_loopback else peers.get(str(addr), 'other')] += 1
print(json.dumps(counts))
""", stdin=json.dumps(peers))
    print("A pool established connections:", counts)


def dialogue(cmd, cwd, env, answers):
    # Compose exec -T can drain a pipe. Like the operator, answer *after*
    # each prompt, never feed confirmations to a nested Docker process.
    pending = answers.splitlines()
    output = bytearray()
    observe = "ACTION=export" in cmd
    deadline = time.monotonic() + 720
    with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as process:
        try:
            while True:
                if not select.select([process.stdout], [], [], 15 if observe and not pending else 360)[0]:
                    if observe and not pending and time.monotonic() < deadline:
                        pool_observation()
                        continue
                    raise TimeoutError("No operator progress")
                block = os.read(process.stdout.fileno(), 8192)
                if not block:
                    break
                output.extend(block)
                if b"OK: freezing" in output:
                    observe = False
                if output.endswith((b" [yes]: ", "SHA-256 из результата export на A: ".encode(),
                                     "SHA-256 результата rollback с C: ".encode())):
                    if not pending:
                        raise AssertionError("Unexpected prompt")
                    answer = pending.pop(0)
                    if output.endswith(b" [yes]: ") != (answer in ("yes", "no")):
                        raise AssertionError("Unexpected prompt type")
                    if observe and not pending:
                        pool_observation()
                    process.stdin.write((answer + "\n").encode())
                    process.stdin.flush()
                    output.extend(b"\n")
            status = process.wait(timeout=10)
        finally:
            if process.poll() is None:
                process.kill()
    if not status:
        assert not pending
    return status, output.decode()


def run(*cmd, cwd=ROOT, env=None, stdin="", stop=None):
    if cmd[:2] == ("make", "dmz") and stdin:
        status, output = dialogue(cmd, cwd, env, stdin)
    else:
        result = subprocess.run(cmd, cwd=cwd, env=env, input=stdin, text=True, capture_output=True, timeout=720)
        status, output = result.returncode, result.stdout + "\n" + result.stderr
    if stop:
        if status and stop in output:
            print("OK: expected refusal:", stop)
            return output
        raise AssertionError("Expected refusal: " + stop)
    if status:
        # Never publish stderr from services, Docker configuration or operator inputs.
        for line in output.splitlines():
            if line.startswith(("STOP:", "OK: LiteLLM", "OK: pausing", "OK: freezing", "OK: dumped",
                                "OK: quiesc", "DMZ:", "route/", "# readiness")):
                print(line)
        raise RuntimeError(f"{cmd[0]} {cmd[1]}: exit {status}")
    return output.strip()


def docker(*cmd, **kwargs):
    return run("docker", *cmd, **kwargs)


def private(path, values):
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    path.chmod(0o600)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def deliver(folder):
    lines = (ROOT / "docs/dmz.md").read_text().splitlines()
    for prefix in ("docker image tag ru-llm-proxy-", "docker image tag postgres:", "git archive -o dmz-files.tar"):
        args = shlex.split(next(line for line in lines if line.startswith(prefix)))
        if prefix.startswith("git"):
            args[3] = str(folder / args[3])
        else:
            args[3] = args[3].replace("ru-llm-proxy-", PROJECT + "-")
        run(*args)
    run("tar", "-xf", "dmz-files.tar", cwd=folder)

    def identities():
        return {k: docker("image", "inspect", "--format", "{{.Id}}", image) for k, image in IMAGES.items()}

    ids = identities()
    archive = folder / "dmz-images.tar"
    for images in (list(IMAGES.values()), [POOL]):
        docker("image", "save", "-o", str(archive), *images)
        digest = sha(archive)
        if len(images) == 3:
            docker("image", "rm", *images)
        else:
            # A previously installed pool image differs, but its dependencies stay put.
            docker("build", "--network", "none", "-t", POOL, "-",
                   stdin=f"FROM {PROJECT}-codex-lb:latest\nLABEL fixture=previous\n")
            previous = identities()
            assert {name for name in ids if ids[name] != previous[name]} == {"DMZ_POOL_ID"}
        assert digest == sha(archive)
        docker("image", "load", "-i", str(archive))
        assert ids == identities()
        archive.unlink()
        print("OK: save/load images:", len(images))
    return ids


# The fixture runs only in a newly built, isolated lab. One paused account, no OAuth.
FIXTURE = """
import asyncio, hashlib, os, sys
from datetime import datetime
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from app.core.crypto import TokenEncryptor
from app.db.models import Account, AccountStatus, ApiKey, DashboardSettings

async def main(stage):
    engine = create_async_engine(os.environ["CODEX_LB_DATABASE_URL"])
    cipher = TokenEncryptor()
    async with AsyncSession(engine) as db:
        if stage == "seed":
            key = sys.stdin.readline().strip()
            assert not await db.get(Account, "fixture")
            db.add(Account(id="fixture", email="lab@example.test", plan_type="plus",
                status=AccountStatus.PAUSED, last_refresh=datetime.utcnow(),
                access_token_encrypted=cipher.encrypt("not-an-access-token"),
                refresh_token_encrypted=cipher.encrypt("initial"),
                id_token_encrypted=cipher.encrypt("not-an-id-token")))
            db.add(ApiKey(id="fixture", name="fixture", key_hash=hashlib.sha256(key.encode()).hexdigest(),
                          key_prefix=key[:10]))
            settings = await db.get(DashboardSettings, 1)
            if not settings:
                settings = DashboardSettings(id=1)
                db.add(settings)
            settings.api_key_auth_enabled = True
            await db.commit()
        else:
            item = await db.get(Account, "fixture")
            assert item.status == AccountStatus.PAUSED
            assert cipher.decrypt(item.refresh_token_encrypted) == ("changed" if stage == "verify" else "initial")
            if stage == "change":
                item.refresh_token_encrypted = cipher.encrypt("changed")
                await db.commit()
    await engine.dispose()
asyncio.run(main(sys.argv[1]))
"""


def fixture(project, stage, key=""):
    pool = docker("ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
                  "--filter", "label=com.docker.compose.service=codex-lb").split()
    assert len(pool) == 1
    docker("exec", "-i", pool[0], "python", "-c", FIXTURE, stage, stdin=key)
    print("OK: encrypted fixture", stage)


def handoff(source, target, name, report):
    src = source / name
    dest = target / name
    digest = sha(src)
    assert digest in report and src.stat().st_mode & 0o777 == 0o600
    shutil.copyfile(src, dest)
    dest.chmod(0o600)
    assert sha(dest) == digest and dest.stat().st_mode & 0o777 == 0o600
    return digest


def replicas():
    return set(docker("ps", "-q", "--filter", f"label=com.docker.compose.project={PROJECT}",
                      "--filter", "label=com.docker.compose.service=litellm").split())


def gateway(path, key, payload=None):
    request = urllib.request.Request("http://127.0.0.1:4000" + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=30) as reply:
        return json.load(reply)


def check_state(key):
    assert len(replicas()) == 2
    models = {item["id"] for item in gateway("/v1/models", key)["data"]}
    assert {"gpt-6.3-astra", "gpt-6-luna", "glm-5.3"} <= models
    assert docker("exec", "ru-llm-proxy-redis", "redis-cli", "GET", "operator:sentinel") == "initial"
    print("OK: two replicas, original virtual key, GPT + GLM catalog and Redis")


def upgrade_local(primary, master, api_key):
    # Same runtime images for this transition; switch the actual deployment files in place.
    assert os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
    candidate = run("git", "rev-parse", "HEAD")
    assert run("git", "rev-parse", "v0.8.0^{commit}") == BASELINE and candidate != BASELINE
    run("git", "merge-base", "--is-ancestor", BASELINE, candidate)
    run("git", "switch", "--detach", BASELINE)
    run("make", "up", env=primary)
    fixture(PROJECT, "seed", api_key)
    key = gateway("/key/generate", master, {"key_alias": "operator-synthetic"})["key"]
    assert docker("exec", "ru-llm-proxy-redis", "redis-cli", "SET", "operator:sentinel", "initial") == "OK"
    check_state(key)
    for revision in (candidate, BASELINE, candidate):
        print("Local switch:", revision[:12])
        run("python3", "scripts/deployment.py", "compose", "stop", "-t", "-1", "litellm", env=primary)
        assert not replicas()
        run("git", "switch", "--detach", revision)
        run("make", "up", env=primary)
        run("make", "health", env=primary)
        check_state(key)
        fixture(PROJECT, "initial")
        for replica in replicas():
            route = docker("exec", replica, "python", "-c", "import os; print(os.getenv('CODEX_LB_BASE_URL', ''))")
            assert route == ("" if revision == BASELINE else "http://codex-lb:2455/v1")
    print("OK: v0.8.0 -> local -> v0.8.0 -> local before export")
    return key


def rehearse(tmp, bridge, gate, *, fresh):
    c = tmp / "server-c"
    c.mkdir()
    images = deliver(c)
    a_files, c_files = tmp / "transfer-a", tmp / "transfer-c"
    api_key = "sk-" + secrets.token_hex(24)
    password = secrets.token_hex(18)
    settings = dict(
        LITELLM_MASTER_KEY="sk-" + secrets.token_hex(24), LITELLM_SALT_KEY=secrets.token_hex(24),
        UI_USERNAME="operator", UI_PASSWORD=secrets.token_hex(24), POSTGRES_PASSWORD=password,
        LITELLM_DB_URL=f"postgresql://litellm:{password}@db:5432/litellm", ZAI_API_KEY="not-a-key",
        HTTPS_PROXY=f"http://{bridge}:3128",
        NO_PROXY="localhost,127.0.0.1,db,redis,presidio-analyzer,litellm,nginx,codex-lb,codex-lb-db")
    if not fresh:
        settings.update(CODEX_LB_API_KEY=api_key, CODEX_LB_POSTGRES_PASSWORD=secrets.token_hex(24))
    private(ROOT / ".env", settings)
    private(tmp / "small.env", dict(ANALYZER_REPLICAS=1, TRITON_REPLICAS=1, LITELLM_REPLICAS=2))
    (tmp / "nodes.json").write_text(json.dumps({"primary": {"source_cidrs": [bridge + "/32"]},
                                                "compute": {"analyzer_url": f"http://{bridge}:15001"}}))
    primary = dict(os.environ, NODE_ROLE="primary", NODE_CONFIG=str(tmp / "nodes.json"),
                   TOPOLOGY="production", TOPOLOGY_ENV=str(tmp / "small.env"),
                   STACK="litellm-presidio" if fresh else EXTENDED)
    server = {k: os.environ[k] for k in ("HOME", "PATH")}
    print("A: production, two LiteLLM replicas", primary["STACK"])
    if fresh:
        run("make", "up", env=primary)
    else:
        key = upgrade_local(primary, settings["LITELLM_MASTER_KEY"], api_key)
    cfg = dict(images, DMZ_API_HOST=HOST, DMZ_ADMIN_HOST="admin.example.test",
               DMZ_API_BIND_IP="127.0.0.1", DMZ_ADMIN_BIND_IP="127.0.0.2",
               DMZ_ALLOWED_PROXY_IPS="172.16.0.0/12,127.0.0.1/32", DMZ_ALLOWED_ADMIN_IPS="192.0.2.1/32",
               DMZ_TLS_CERT_FILE=ROOT / "certs/lab.crt", DMZ_CA_FILE=ROOT / "certs/lab.crt",
               DMZ_TLS_KEY_FILE=tmp / "lab.key", DMZ_TRANSFER_DIR=c_files)
    private(ROOT / ".env.dmz-target", dict(CODEX_LB_BASE_URL=f"https://{HOST}/v1", DMZ_TRANSFER_DIR=a_files))

    def action(node, name, answers="", *, stop=None, check=False):
        print(node, name, "check-only" if check else "")
        return run("make", "dmz", "ACTION=" + name, *(["CHECK_ONLY=1"] if check else []),
                   cwd=c if node == "C" else ROOT, env=server if node == "C" else primary,
                   stdin=answers, stop=stop)

    def quiesce():
        assert len(replicas()) == 2
        action("A", "rollback", stop="Сначала выполните ACTION=quiesce")
        action("A", "quiesce", "yes\n")
        assert not replicas() and "phase: quiesced" in action("A", "status")
        run("make", "up", env=dict(primary, STACK=EXTENDED), stop="LiteLLM остановлен для переноса")
        assert not replicas()

    private(c / ".env.dmz", dict(cfg, DMZ_POOL_ID="sha256:" + "0" * 64))
    action("C", "prepare", stop="Перенесите со сборочного сервера")
    private(c / ".env.dmz", dict(cfg, DMZ_API_HOST="untrusted.example.test"))
    action("C", "prepare", stop="SSLCertVerificationError")
    private(c / ".env.dmz", cfg)
    action("C", "prepare")
    if fresh:
        action("A", "admit", "yes\n")
        action("C", "initialize", "yes\nno\n", stop="Нет подтверждения администратора")
        assert "phase: initializing" in action("C", "status")
        fixture("ru-codex-dmz", "seed", api_key)
        action("C", "initialize", "yes\n")
        action("A", "activate", stop="Нужен ключ нового пула")
        private(ROOT / ".env", dict(settings, CODEX_LB_API_KEY=api_key))
        assert "OK: Nginx -> LiteLLM: 2" in action("A", "activate", "yes\n")
        action("A", "health")
        quiesce()
        action("C", "stop", "yes\n")
        assert "OK: Nginx -> LiteLLM: 2" in action("A", "rollback", "yes\n")
        run("make", "health", env=primary)
        assert "phase: stopped" in action("C", "status")
        assert not list(a_files.iterdir()) and not list(c_files.iterdir())
        print("OK: base -> remote -> base; no imported or exported data")
        return
    # Only this disposable GitHub VM: verify the actual restart policy before export.
    assert os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
    assert "probe running: 1" in action("C", "status")
    run("sudo", "systemctl", "restart", "docker")
    for _ in range(60):
        if subprocess.run(["make", "health"], env=primary, capture_output=True).returncode == 0:
            break
        time.sleep(3)
    else:
        raise AssertionError("A did not recover after restarting the runner's Docker engine")
    assert "probe running: 0" in action("C", "status")
    action("C", "prepare")
    original = replicas()
    assert len(original) == 2
    gate.deny = True
    denied = gate.seen["admission"]
    action("A", "export", stop="STOP:", check=True)
    assert gate.seen["admission"] > denied
    gate.deny = False
    fixture(PROJECT, "initial")
    before = gate.seen.copy()
    action("A", "export", check=True)
    assert gate.seen["admission"] - before["admission"] == 6
    assert gate.seen["late"] - before["late"] >= 2
    assert replicas() == original
    report = action("A", "export", "yes\nyes\n")
    assert (report.index("OK: pausing") < report.index("OK: LiteLLM остановлены: 2")
            < report.index("OK: no established inbound") < report.index("OK: freezing")
            < report.index("OK: dumped") < report.index("OK: exported"))
    status = action("A", "status")
    assert "phase: exported" in status and replicas() == original
    assert "codex-lb running: 0" in status and "codex-lb-db running: 0" in status
    run("make", "up", env=primary, stop="Запуск местного пула заблокирован")
    digest = handoff(a_files, c_files, "to-c.dmz.tar", report)
    action("C", "import", "yes\n" + "0" * 64 + "\n", stop="SHA-256 не совпадает")
    action("C", "import", f"yes\n{digest}\n")
    action("C", "import", stop="Недопустимая операция")
    fixture("ru-codex-dmz", "change")
    report = action("A", "activate", "yes\n")
    assert "OK: Nginx -> LiteLLM: 2" in report
    check_state(key)
    for i in (1, 2):
        assert report.count(f"OK: LiteLLM {i}: catalog") == 2
    action("A", "health")
    action("C", "stop", "yes\n")
    action("A", "health", stop="STOP:")
    action("C", "start")
    action("A", "health")
    quiesce()
    report = action("C", "rollback", "yes\n")
    assert "OK: no established inbound" in report
    action("C", "start", stop="Недопустимая операция")
    digest = handoff(c_files, a_files, "to-a.dmz.tar", report)
    assert "OK: Nginx -> LiteLLM: 2" in action("A", "rollback", f"yes\n{digest}\n")
    check_state(key)
    fixture(PROJECT, "verify")
    assert "phase: local" in action("A", "status") and len(replicas()) == 2
    assert "phase: returned" in action("C", "status")
    run("make", "health", env=primary)
    for folder in (a_files, c_files):
        assert folder.stat().st_mode & 0o777 == 0o700
        for name in ("to-a.dmz.tar", "to-c.dmz.tar"):
            (folder / name).unlink()
        assert not list(folder.iterdir())
    print("OK: local -> remote -> local; changed encrypted state, two replicas, no live calls")


if __name__ == "__main__":
    if not (os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.getenv("COMPOSE_PROJECT_NAME") == PROJECT and not (ROOT / ".env").exists()
            and not docker("ps", "-aq") and not docker("volume", "ls", "-q")):
        raise SystemExit("Requires an empty, disposable GitHub-hosted runner")
    tmp = Path(os.environ["RUNNER_TEMP"])
    bridge = docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
    with serving((bridge, 15001), Handler), inspector(bridge, ROOT / "certs/lab.crt", tmp / "lab.key") as gate:
        rehearse(tmp, bridge, gate, fresh=os.environ["LAB_INSTALL"] == "fresh")
