"""Shared local state for the operator. No RPC, shell evaluation or Docker secrets in reports."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "deploy/generated/dmz"
DB = "codex-lb-db"
POOL = "codex-lb"
VERSION = "1.25.0-beta.9"


class Stop(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Stop(message)


def confirm(message):
    require(input(message + " [yes]: ").strip() == "yes", "Нет подтверждения администратора")


def run(*command, env=None, data=None, stdin=None, stdout=None, timeout=180):
    # In particular, do not surface stderr from Compose or pg_restore.
    try:
        result = subprocess.run(command, env=env, cwd=ROOT, input=data, stdin=stdin,
                                stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Stop(f"Тайм-аут {command[0]}: проверьте состояние перед продолжением") from None
    require(not result.returncode, f"{command[0]}: {command[1]} завершился с кодом {result.returncode}")
    return (result.stdout or b"").decode().strip()


def private_dir(path):
    require(path.is_absolute() and not path.is_symlink(), "Нужен абсолютный путь к каталогу")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o077,
            "Каталог переноса или состояния должен принадлежать оператору и иметь права 0700")
    return path


def write(path, text):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def parameters(path, keys, optional=()):
    values = {}
    for line in path.read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.strip().partition("=")
        require(sep and (key in keys or key in optional) and key not in values and value.strip(),
                "Проверьте параметры " + path.name)
        values[key] = value.strip()
    missing = set(keys) - values.keys()
    require(not missing, "Не хватает параметров: " + ", ".join(sorted(missing)))
    return values


@contextmanager
def locked():
    private_dir(STATE)
    with (STATE / "lock").open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("На узле уже выполняется операция DMZ") from None
        yield


class Journal:
    def __init__(self, host, project, config):
        self.path = STATE / "state.json"
        self.info = {"host": host, "project": project, "config": str(config.resolve()), "phase": "new"}
        if self.path.exists():
            saved = json.loads(self.path.read_text())
            require(all(saved[k] == self.info[k] for k in ("host", "project", "config")),
                    "Состояние принадлежит другому проекту или конфигурации")
            self.info = saved

    @property
    def phase(self):
        return self.info["phase"]

    def expect(self, *phases):
        require(self.phase in phases, f"Недопустимая операция в состоянии {self.phase}; выполните status")

    def save(self, phase, **fields):
        self.info.update(fields, phase=phase)
        write(self.path, json.dumps(self.info, sort_keys=True))
        print("OK:", phase, flush=True)


class Stack:
    def compose(self, *args, **kwargs):
        return run(*self.command, *args, env=self.env, **kwargs)

    def up(self, *services, recreate=False):
        flags = ["--force-recreate"] if recreate else []
        self.compose("up", "-d", "--no-build", "--pull", "never", "--no-deps",
                     "--wait", "--wait-timeout", "150", *flags, *services, timeout=180)

    def ids(self, service, stopped=False):
        args = ["docker", "ps", "-aq" if stopped else "-q"]
        for label in (f"project={self.project}", f"service={service}", "oneoff=False"):
            args.extend(["--filter", "label=com.docker.compose." + label])
        return run(*args).split()

    def one(self, service):
        ids = self.ids(service)
        require(len(ids) == 1, f"Ожидается один работающий {service}")
        return ids[0]

    def sql(self, statement):
        return self.compose("exec", "-T", DB, "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                            "-U", "codex_lb", "-d", "codex_lb", "-c", statement)

    def inventory(self):
        result = self.sql("SELECT (SELECT count(*) FROM accounts), (SELECT count(*) FROM api_keys), "
                          "(SELECT bool_and(api_key_auth_enabled) FROM dashboard_settings)")
        require(re.fullmatch(r"[1-9]\d*\|[1-9]\d*\|t", result),
                "Нужны подписки, служебный ключ и включённое API key authentication")
        return result

    def stop_pool(self):
        ids = self.ids(POOL, stopped=True)
        if ids:
            require(len(ids) == 1, "Обнаружено несколько владельцев OAuth")
            run("docker", "update", "--restart=no", ids[0])
            self.compose("stop", "-t", "90", POOL)
            exit_code = run("docker", "inspect", "--format", "{{.State.ExitCode}}", ids[0])
            require(exit_code in {"0", "143"}, "Пул завершился нештатно. Проверьте его состояние")
        require(not self.ids(POOL), "Прежний пул не остановлен")

    def drain(self):
        # Refuse to cut an active connection, including an idle keep-alive.
        script = """
from pathlib import Path
import time
for _ in range(120):
    tables = list(Path('/proc/net').glob('tcp*'))
    if not tables:
        raise SystemExit(1)
    if not any(row.split()[1].endswith(':0997') and row.split()[3] == '01'
               for p in tables for row in p.read_text().splitlines()[1:]):
        print('idle')
        break
    time.sleep(1)
else:
    print('busy')
"""
        pool = self.one(POOL)
        try:
            result = run("docker", "exec", pool, "python", "-c", script)
        except Stop:
            raise Stop("Не удалось проверить соединения с пулом. Проверьте Docker и состояние пула") from None
        require(result != "busy", "За 120 с соединения с пулом не закрылись. Проверьте оставшихся клиентов")
        require(result == "idle", "Не подтверждено отсутствие соединений с пулом")
        print("OK: no established inbound pool connections")

    def verify_inventory(self):
        require(self.inventory() == self.journal.info["inventory"], "Расхождение подписок или ключей")

    def status(self):
        print("host:", self.journal.info["host"], "phase:", self.journal.phase)
        for name in self.services:
            print(name, "running:", len(self.ids(name)))
        if self.journal.phase in ("exported", "returned"):
            print("SHA-256:", self.journal.info["digest"])
        if self.journal.phase == "restoring":
            print("STOP: продолжайте только с тем же архивом в новых томах")
