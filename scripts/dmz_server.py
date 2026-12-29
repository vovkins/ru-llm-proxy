"""Local operations on the DMZ server, independent of the primary's environment."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import ssl
from pathlib import Path

from dmz_common import (DB, POOL, ROOT, STATE, VERSION, Journal, Stack, confirm, parameters,
                        private_dir, require, run, write)
from dmz_probe import DMZ_FQDN
from dmz_transfer import export_pool, restore_pool

IMAGES = {"DMZ_POOL_ID": "dmz-codex-lb:" + VERSION, "DMZ_POSTGRES_ID": "dmz-postgres:16",
          "DMZ_NGINX_ID": "nginx:1.27-alpine"}
KEYS = {"DMZ_API_HOST", "DMZ_ADMIN_HOST", "DMZ_API_BIND_IP", "DMZ_ADMIN_BIND_IP",
        "DMZ_ALLOWED_PROXY_IPS", "DMZ_ALLOWED_ADMIN_IPS", "DMZ_TLS_CERT_FILE", "DMZ_TLS_KEY_FILE",
        "DMZ_CA_FILE", "DMZ_TRANSFER_DIR", *IMAGES}


def acl(value):
    networks = [ipaddress.IPv4Network(item.strip()) for item in value.split(",")]
    require(all(net.prefixlen for net in networks), "Не допускается доступ от всех источников")
    return " ".join(f"allow {net};" for net in networks)


def render(config, probe):
    api_port = config.get("DMZ_API_PORT", "443")
    require(api_port in {"443", "2455"}, "DMZ_API_PORT: допустимы 443 и 2455")
    single_ip = api_port == "2455"
    for role in ("API", "ADMIN"):
        host = config[f"DMZ_{role}_HOST"]
        ip = ipaddress.IPv4Address(config[f"DMZ_{role}_BIND_IP"])
        require(not (ip.is_unspecified or ip.is_multicast), "Укажите конкретный адрес интерфейса")
        if not (single_ip and host == str(ip)):
            require(len(host) <= 253 and re.fullmatch(DMZ_FQDN, host), f"Проверьте DMZ_{role}_HOST: нужен FQDN")
    if single_ip:
        require(config["DMZ_API_BIND_IP"] == config["DMZ_ADMIN_BIND_IP"],
                "Для схемы с портом 2455 укажите один IPv4 для API и управления")
    else:
        require(config["DMZ_API_BIND_IP"] != config["DMZ_ADMIN_BIND_IP"]
                and config["DMZ_API_HOST"] != config["DMZ_ADMIN_HOST"], "Нужны разные входы API и управления")
    fields = dict(API_HOST=config["DMZ_API_HOST"], ADMIN_HOST=config["DMZ_ADMIN_HOST"],
                  PROXY_ACL=acl(config["DMZ_ALLOWED_PROXY_IPS"]),
                  ADMIN_ACL=acl(config["DMZ_ALLOWED_ADMIN_IPS"]),
                  BACKEND="probe" if probe else POOL,
                  AUTH=('if ($http_authorization != "") { return 403; }' if probe
                        else 'if ($http_authorization !~ "^Bearer [^ ]+$") { return 401; }'))
    text = (ROOT / "nginx/templates/dmz.conf.template").read_text()
    for key, value in fields.items():
        text = text.replace("@" + key + "@", value)
    return text


def check_tls(config):
    for name in ("DMZ_TLS_CERT_FILE", "DMZ_TLS_KEY_FILE", "DMZ_CA_FILE"):
        path = Path(config[name])
        require(path.is_absolute() and path.is_file(), "Проверьте путь " + name)
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(config["DMZ_TLS_CERT_FILE"], config["DMZ_TLS_KEY_FILE"], password="")
    client = ssl.create_default_context(cafile=config["DMZ_CA_FILE"])
    if ssl.HAS_NEVER_CHECK_COMMON_NAME:
        client.hostname_checks_common_name = False
    # In-memory handshakes check both endpoint identities and the chain without binding any port.
    for role in ("API", "ADMIN"):
        a, b, c, d = [ssl.MemoryBIO() for _ in range(4)]
        peer = server.wrap_bio(a, b, server_side=True)
        host = config[f"DMZ_{role}_HOST"]
        caller = client.wrap_bio(c, d, server_hostname=host)
        for _ in range(8):
            try:
                caller.do_handshake()
                break
            except ssl.SSLWantReadError:
                a.write(d.read())
            try:
                peer.do_handshake()
            except ssl.SSLWantReadError:
                pass
            c.write(b.read())
        else:
            require(False, "Не удалось проверить TLS")
        # Some Python 3.9 builds cannot disable CN fallback. TLS still checks the name.
        if not ssl.HAS_NEVER_CHECK_COMMON_NAME:
            required = "DNS" if re.fullmatch(DMZ_FQDN, host) else "IP Address"
            names = caller.getpeercert().get("subjectAltName", ())
            if not any(kind == required for kind, _ in names):
                raise ssl.SSLCertVerificationError(f"DMZ_{role}_HOST requires a {required} SAN")


class Server(Stack):
    project = "ru-codex-dmz"
    services = ("nginx", "probe", DB, POOL)

    def __init__(self):
        path = ROOT / ".env.dmz"
        self.config = parameters(path, KEYS, optional={
            "DMZ_API_PORT", "LOG_FORMAT", "LOG_LEVEL", "LOG_MAX_EVENT_BYTES"})
        self.folder = private_dir(Path(self.config["DMZ_TRANSFER_DIR"]))
        self.journal = Journal("C", self.project, path)
        self.command = ["docker", "compose", "-p", self.project, "--env-file", os.devnull,
                        "-f", "docker-compose.dmz.yml", "--profile", "admission"]
        self.env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_CONFIG")}
        self.env.update(self.config)
        secret = STATE / "db.password"
        if not secret.exists():
            require(self.journal.phase == "new", "Утрачен локальный пароль БД. Восстановите состояние C")
            self.env["DMZ_DB_PASSWORD"] = secrets.token_urlsafe(36)
        else:
            self.env["DMZ_DB_PASSWORD"] = secret.read_text()
        require(re.fullmatch("[a-zA-Z0-9_-]{48}", self.env["DMZ_DB_PASSWORD"]), "Проверьте локальный пароль БД")
        if self.journal.info.get("generation"):
            self.env["CODEX_LB_RESTORE_ID"] = self.journal.info["generation"]
            self.command.extend(["-f", "docker-compose.returned.yml"])

    def fresh_destination(self):
        confirm("Предыдущая попытка не завершена. Сохранить тома и повторить в новых?")
        self.compose("rm", "--stop", "--force", DB)
        if not self.journal.info.get("generation"):
            self.command.extend(["-f", "docker-compose.returned.yml"])
        self.journal.save("restoring", generation=secrets.token_hex(16))
        self.env["CODEX_LB_RESTORE_ID"] = self.journal.info["generation"]

    def validate(self):
        render(self.config, True)
        check_tls(self.config)
        self.compose("config", "--quiet")
        for key, image in IMAGES.items():
            expected = self.config[key]
            require(re.fullmatch("sha256:[a-f0-9]{64}", expected), f"Нужен полный ID {key}")
            actual = run("docker", "image", "ls", "--no-trunc", "-q", image)
            require(actual == expected, f"Перенесите со сборочного сервера нужный образ {image}")
        print("OK: images, TLS, Compose")

    def gateway(self, probe=False):
        write(STATE / "nginx.conf", render(self.config, probe))
        self.up("nginx", recreate=True)

    def prepare(self):
        self.journal.expect("new", "preparing", "prepared")
        self.validate()
        require(not self.ids(POOL, True) and not self.ids(DB, True), "На C уже есть пул или БД")
        if self.journal.phase == "new":
            for volume in ("codex-lb-data", "codex-lb-pgdata"):
                name = self.project + "_" + volume
                require(not run("docker", "volume", "ls", "-q", "--filter", "name=^" + name + "$"),
                        "Уже существуют тома C, автоматическое использование запрещено")
            require(not self.ids("nginx", True) and not self.ids("probe", True), "Имя проекта C уже занято")
            write(STATE / "db.password", self.env["DMZ_DB_PASSWORD"])
        info = json.loads(run("docker", "info", "--format", '{"cpus":{{.NCPU}},"memory":{{.MemTotal}}}'))
        print("CPU:", info["cpus"], "RAM MiB:", info["memory"] // 2**20,
              "transfer free MiB:", shutil.disk_usage(self.folder).free // 2**20)
        # Probe local addresses without asking the operator to bind a privileged
        # port. Docker's publication of both ports is the authoritative check.
        for role in ("API", "ADMIN"):
            with socket.socket() as sock:
                sock.bind((self.config[f"DMZ_{role}_BIND_IP"], 0))
        self.journal.save("preparing")
        self.compose("run", "--rm", "--no-deps", "--pull", "never", "-T", "--entrypoint", "python",
                     "probe", "-c", "import ssl,socket\nfor host in ('chatgpt.com','auth.openai.com'):\n"
                     " with socket.create_connection((host,443),timeout=10) as sock:\n"
                     "  ssl.create_default_context().wrap_socket(sock,server_hostname=host).close()")
        print("OK: DNS and TLS (not OAuth/WS)")
        check_postgres(IMAGES["DMZ_POSTGRES_ID"])
        self.up("probe", recreate=True)
        self.gateway(probe=True)
        self.journal.save("prepared")
        print("OK: ответчик доступен до 30 минут. Далее на A: ACTION=export")

    def initialize(self):
        """First install only. Keep the authenticated API disconnected until bootstrap is complete."""
        self.journal.expect("prepared", "initializing")
        self.validate()
        if self.journal.phase == "prepared":
            confirm("Только новая установка: на A пройден admit, старого пула и подписок нет?")
            require(not self.ids(POOL, True) and not self.ids(DB, True), "Обнаружен существующий пул")
            self.journal.save("initializing", fresh=True)
        self.compose("rm", "--stop", "--force", "probe")
        self.up(DB)
        self.up(POOL)
        self.gateway(probe=True)
        confirm("В закрытой панели настроены администратор, подписки, API key authentication и служебный ключ?")
        self.inventory()
        self.gateway()
        self.journal.save("serving")
        print("OK: сохраните служебный ключ только в ENV_FILE A, затем ACTION=activate")

    def receive(self):
        self.journal.expect("prepared", "restoring", "restored", "starting")
        self.validate()
        if self.journal.phase in {"prepared", "restoring"}:
            confirm("Старый пул остановлен, повторный запуск исключён, архив актуален?")
            digest = input("SHA-256 из результата export на A: ").strip()
            self.compose("rm", "--stop", "--force", "probe", "nginx")
            restore_pool(self, "to-c", digest)
        self.journal.save("starting")
        self.up(DB)
        self.verify_inventory()
        self.up(POOL)
        self.gateway()
        self.journal.save("serving")
        print("OK: проверьте подписки через закрытый вход. Далее на A: ACTION=activate")

    def rollback(self):
        require(not self.journal.info.get("fresh"), "При новой установке используйте stop без переноса в A")
        self.journal.expect("prepared", "preparing", "restoring", "restored", "starting", "serving",
                            "stopped", "returning")
        if self.journal.phase in {"prepared", "preparing", "restoring", "restored"}:
            require(not self.ids(POOL, True), "Нельзя подтвердить отсутствие запуска C")
            self.compose("rm", "--stop", "--force", "probe", "nginx")
            if self.ids(DB):
                self.compose("stop", DB)
            self.journal.save("cancelled")
            print("OK: C не запускался. Далее на A: ACTION=rollback")
            return
        confirm("На A подтверждён quiesced, потоки завершены и вход на C отключён?")
        if self.ids(POOL):
            self.drain()
        self.journal.save("returning")
        self.stop_pool()
        self.up(DB)
        digest = export_pool(self, "to-a")
        self.compose("stop", "nginx", DB)
        self.journal.save("returned", digest=digest)
        print("OK: to-a.dmz.tar SHA-256:", digest, "Перенесите на A, ACTION=rollback")

    def stop(self):
        # A failed start can leave services running before the journal changes.
        self.journal.expect("serving", "stopped")
        confirm("Доступ закрыт и все активные запросы завершены?")
        self.compose("stop", "nginx", POOL, DB)
        self.journal.save("stopped")

    def start(self):
        self.journal.expect("stopped", "serving")
        self.validate()
        self.up(DB)
        self.up(POOL)
        self.gateway()
        self.journal.save("serving")

    def metrics(self):
        self.journal.expect("serving")
        output = run("docker", "exec", self.one(POOL), "python", "-c",
                     "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9090/metrics',"
                     "timeout=5).read(16777216).decode())")
        hits = 0
        for line in output.splitlines():
            if line.startswith("#") or "bridge" not in line.split("{", 1)[0]:
                continue
            match = re.fullmatch(r"([a-zA-Z0-9_:]+)(?:\{([^}]*)\})? ([0-9.eE+-]+)", line)
            if match:
                labels = re.findall(r'(\w+)="(bridge|create|reuse|reconnect)"', match[2] or "")
                print(match[1], " ".join(f"{k}={v}" for k, v in labels), match[3])
                hits += 1
        require(hits, "Метрики bridge не найдены, повторное использование не подтверждено")


def check_postgres(image):
    run("docker", "run", "--rm", "--pull", "never", "--network", "none",
        "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
        "--entrypoint", "sh", image, "-ec",
        'docker-entrypoint.sh postgres & pid=$!; trap "kill $pid" EXIT; '
        'for i in $(seq 1 45); do pg_isready -h 127.0.0.1 -U postgres && break; sleep 1; done; '
        'export PGHOST=127.0.0.1 PGUSER=postgres; createdb sample; createdb restored; '
        'psql -d sample -c "CREATE TABLE probe(id int)"; pg_dump -Fc sample -f /tmp/dump; '
        'pg_restore -e -d restored /tmp/dump; psql -d restored -c "SELECT * FROM probe"')
    print("OK: isolated pg_dump/pg_restore")
