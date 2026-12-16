"""Black-box operator drill on a disposable GitHub runner. No imports from scripts/."""
import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
from pathlib import Path

from dmz_inspection import HOST, inspector, serving
from mock_openai_upstream import Handler


ROOT = Path(__file__).resolve().parents[2]
PROJECT = "operator-lab"
POOL = "dmz-codex-lb:1.24.0"
IMAGES = {"DMZ_POOL_ID": POOL, "DMZ_NGINX_ID": "nginx:1.27-alpine", "DMZ_POSTGRES_ID": "dmz-postgres:16"}
EXTENDED = "litellm-presidio-codex-lb"


def run(*cmd, cwd=ROOT, env=None, stdin="", stop=None):
    result = subprocess.run(cmd, cwd=cwd, env=env, input=stdin, text=True, capture_output=True, timeout=720)
    output = result.stdout + result.stderr
    if stop:
        if result.returncode and stop in output:
            print("OK: expected refusal:", stop)
            return output
        raise AssertionError("Expected refusal: " + stop)
    if result.returncode:
        # Never publish stderr from services, Docker configuration or operator inputs.
        for line in output.splitlines():
            if line.startswith(("STOP:", "OK: LiteLLM", "DMZ:", "route/", "# readiness")):
                print(line)
        raise RuntimeError(f"{cmd[0]} {cmd[1]}: exit {result.returncode}")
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
        docker("image", "rm", *images)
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


def rehearse(tmp, bridge, gate):
    c = tmp / "server-c"
    c.mkdir()
    images = deliver(c)
    a_files, c_files = tmp / "transfer-a", tmp / "transfer-c"
    api_key = "sk-" + secrets.token_hex(24)
    password = secrets.token_hex(18)
    private(ROOT / ".env", dict(
        LITELLM_MASTER_KEY="sk-" + secrets.token_hex(24), LITELLM_SALT_KEY=secrets.token_hex(24),
        UI_USERNAME="operator", UI_PASSWORD=secrets.token_hex(24), POSTGRES_PASSWORD=password,
        LITELLM_DB_URL=f"postgresql://litellm:{password}@db:5432/litellm", ZAI_API_KEY="not-a-key",
        CODEX_LB_API_KEY=api_key, CODEX_LB_POSTGRES_PASSWORD=secrets.token_hex(24),
        HTTPS_PROXY=f"http://{bridge}:3128", NO_PROXY="localhost,127.0.0.1,db,redis,presidio-analyzer,litellm,nginx,codex-lb,codex-lb-db"))
    private(tmp / "small.env", dict(ANALYZER_REPLICAS=1, TRITON_REPLICAS=1, LITELLM_REPLICAS=2))
    (tmp / "nodes.json").write_text(json.dumps({"primary": {"source_cidrs": [bridge + "/32"]},
                                                "compute": {"analyzer_url": f"http://{bridge}:15001"}}))
    primary = dict(os.environ, NODE_ROLE="primary", NODE_CONFIG=str(tmp / "nodes.json"),
                   TOPOLOGY="production", TOPOLOGY_ENV=str(tmp / "small.env"), STACK=EXTENDED)
    server = {k: os.environ[k] for k in ("HOME", "PATH")}
    print("A: production, local, two LiteLLM replicas")
    run("make", "up", env=primary)
    fixture(PROJECT, "seed", api_key)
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

    private(c / ".env.dmz", dict(cfg, DMZ_POOL_ID="sha256:" + "0" * 64))
    action("C", "prepare", stop="Перенесите со сборочного сервера")
    private(c / ".env.dmz", dict(cfg, DMZ_API_HOST="untrusted.example.test"))
    action("C", "prepare", stop="SSLCertVerificationError")
    private(c / ".env.dmz", cfg)
    action("C", "prepare")
    gate.deny = True
    action("A", "export", stop="STOP:", check=True)
    gate.deny = False
    fixture(PROJECT, "initial")
    before = gate.seen.copy()
    action("A", "export", check=True)
    assert gate.seen["admission"] - before["admission"] == 6
    assert gate.seen["late"] - before["late"] >= 2
    report = action("A", "export", "yes\nyes\n")
    assert "exported" in action("A", "status")
    run("make", "up", env=primary, stop="Запуск местного пула заблокирован")
    digest = handoff(a_files, c_files, "to-c.dmz.tar", report)
    action("C", "import", "yes\n" + "0" * 64 + "\n", stop="SHA-256 не совпадает")
    action("C", "import", f"yes\n{digest}\n")
    action("C", "import", stop="Недопустимая операция")
    fixture("ru-codex-dmz", "change")
    action("A", "activate", "yes\n")
    action("A", "health")
    action("C", "stop", "yes\n")
    action("A", "health", stop="STOP:")
    action("C", "start")
    action("A", "health")
    report = action("C", "rollback", "yes\n")
    action("C", "start", stop="Недопустимая операция")
    digest = handoff(c_files, a_files, "to-a.dmz.tar", report)
    action("A", "rollback", f"yes\n{digest}\n")
    fixture(PROJECT, "verify")
    assert "phase: local" in action("A", "status")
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
        rehearse(tmp, bridge, gate)
