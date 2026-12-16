"""Immutable, validated Nginx configuration generations for local node roles."""

from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
from string import Template
import subprocess
import tempfile
from urllib.parse import urlsplit

from node_config import NodeConfiguration


class BundleError(ValueError):
    """Only operator-safe details belong here. Keep raw failures in __cause__."""

    def __init__(self, code, stage, reason, hint, *, resource=None, errnum=None, returncode=None):
        self.code, self.stage = code, stage
        self.reason, self.hint = reason, hint
        self.resource, self.errno, self.returncode = resource, errnum, returncode
        details = []
        if resource:
            details.append(resource)
        if errnum is not None:
            details.append(f"{errno.errorcode.get(errnum, 'OS')} errno={errnum}")
        if returncode is not None:
            details.append(f"exit={returncode}")
        suffix = f" ({', '.join(details)})" if details else ""
        super().__init__(f"{reason}{suffix}.\n{hint}")

    def diagnostic(self, role):
        return f"[{self.code}] role={role} stage={self.stage}\n{self}"


@contextmanager
def _file_step(stage, operation, resource, *, write=False):
    """Use logical names from the caller, never OSError.filename or strerror."""
    try:
        yield
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            code = "NGINX_WRITE_DENIED" if write else "NGINX_READ_DENIED"
            reason = "Недостаточно прав"
            hint = "Проверьте пользователя запуска (id) и права доступа к каталогу и файлу."
        elif exc.errno == errno.ENOSPC:
            code, reason = "NGINX_DISK_FULL", "Нет свободного места или inode"
            hint = "Проверьте свободное место и inode командами df -h deploy и df -i deploy."
        elif exc.errno == errno.EROFS:
            code, reason = "NGINX_READ_ONLY_FS", "Файловая система доступна только для чтения"
            hint = "Проверьте режим монтирования каталога deploy/generated/."
        elif exc.errno == errno.ENOENT and not write:
            code = "NGINX_TEMPLATE_MISSING" if stage == "render" else "NGINX_BUNDLE_MISSING"
            reason, hint = "Файл не найден", "Проверьте наличие файла и целостность комплекта на этом узле."
        else:
            code = "NGINX_PUBLISH_FAILED" if stage == "publish" else "NGINX_FILE_ERROR"
            reason, hint = "Ошибка файловой системы", "Проверьте тип файла и доступность каталога на этом узле."
        raise BundleError(code, stage, f"{reason} при попытке {operation}", hint,
                          resource=resource, errnum=exc.errno) from exc


def endpoint(config):
    parsed = urlsplit(config.analyzer_url)
    try:
        address = ipaddress.IPv4Address(parsed.hostname)
        if address.is_loopback or address.is_unspecified or address.is_multicast or address.is_reserved:
            raise ValueError
    except ValueError:
        raise BundleError("NGINX_ENDPOINT_INVALID", "render", "NODE_CONFIG требует фиксированный внутренний IPv4",
                          "Проверьте compute.analyzer_url, исключите DNS, IPv6 и loopback.") from None
    return str(address), parsed.port or 80


def render(root, role, config):
    address, port = endpoint(config)
    path = f"nginx/templates/node-{role}.conf.template"
    with _file_step("render", "прочитать шаблон Nginx", path):
        try:
            template = Template((root / path).read_text(encoding="utf-8"))
        except UnicodeError as exc:
            raise BundleError("NGINX_TEMPLATE_INVALID", "render", "Некорректная кодировка шаблона",
                              "Сверьте шаблон с файлом выпуска в UTF-8.", resource=path) from exc
    return template.safe_substitute(COMPUTE_ENDPOINT=f"{address}:{port}",
        SOURCE_RULES="\n    ".join(f"allow {source};" for source in config.source_cidrs)).encode()


@dataclass(frozen=True)
class Bundle:
    directory: Path
    digest: str
    project: str
    role: str

    @property
    def overlay(self):
        return self.directory / "compose.json"


def location(root, project, role):
    if role not in {"primary", "compute"} or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
        raise BundleError("NGINX_CONTEXT_INVALID", "context", "Некорректный локальный контекст bundle",
                          "Проверьте имя проекта Compose и NODE_ROLE.")
    return root / "deploy/generated" / project / role


def payload(role, project, config, content):
    return {"version": 1, "role": role, "project": project,
            "sources": list(config.source_cidrs), "analyzer_url": config.analyzer_url,
            "config_sha256": hashlib.sha256(content).hexdigest()}


def checksum(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def overlay(root, directory, role, config, digest):
    nginx = {"volumes": [
        {"type": "bind", "source": str(root / "nginx/conf.d/node-runtime.conf"),
         "target": "/etc/nginx/conf.d/default.conf", "read_only": True},
        {"type": "bind", "source": str(directory), "target": "/etc/nginx/node-config", "read_only": True}],
        "labels": {"ru-llm-proxy.node-config-sha256": digest}}
    if role == "compute":
        address, port = endpoint(config)
        nginx["ports"] = [{"target": 5001, "published": str(port), "host_ip": address, "protocol": "tcp"}]
    else:
        nginx["sysctls"] = {"net.ipv4.tcp_keepalive_time": "10", "net.ipv4.tcp_keepalive_intvl": "5",
                            "net.ipv4.tcp_keepalive_probes": "3"}
    return {"services": {"nginx": nginx}}


VALIDATION_TIMEOUT = 30
_NGINX_FILES = {
    "/etc/nginx/node-config/default.conf": "default.conf",
    "/etc/nginx/conf.d/default.conf": "nginx/conf.d/node-runtime.conf",
    "/etc/nginx/conf.d/triton.conf": "nginx/conf.d/triton.conf",
    "/etc/nginx/conf.d/litellm-readiness.conf": "nginx/conf.d/litellm-readiness.conf",
    "/etc/nginx/nginx.conf": "nginx.conf",
}
_NGINX_REASONS = {
    "unknown directive": "неизвестная директива",
    "directive is not allowed here": "директива вне допустимого блока",
    "invalid number of arguments": "неверное число аргументов",
    "unexpected": "неожиданный символ или конец файла",
    "invalid parameter": "недопустимый параметр",
    "host not found in upstream": "не удалось определить адрес upstream",
    "permission denied": "отказано в доступе",
    "no such file or directory": "файл или каталог не найден",
}


def _nginx_error(stderr, returncode):
    # Directives, filenames and upstreams in raw Nginx errors can contain private data.
    reason = "Конфигурация не прошла nginx -t"
    for fragment, explanation in _NGINX_REASONS.items():
        if fragment in stderr:
            reason += f" — {explanation}"
            break
    resource = None
    match = re.search(r" in (/etc/nginx/[\w./-]+):([0-9]{1,6})\b", stderr)
    if match and match[1] in _NGINX_FILES:
        resource = f"{_NGINX_FILES[match[1]]}:{match[2]}"
    return BundleError("NGINX_CONFIG_INVALID", "validation", reason,
                       "Сверьте шаблон роли и файлы nginx/conf.d/ с версией выпуска.",
                       resource=resource, returncode=returncode)


def docker_error(exc, stage, image=None):
    """Classify only recognized Docker diagnostics, never forward command output."""
    if isinstance(exc, OSError):
        reason = "Не найден Docker CLI" if exc.errno == errno.ENOENT else "Не удалось запустить Docker CLI"
        return BundleError("NGINX_DOCKER_UNAVAILABLE", stage, reason,
                           "Проверьте command -v docker и права пользователя запуска.", errnum=exc.errno)
    if isinstance(exc, subprocess.TimeoutExpired):
        return BundleError("NGINX_VALIDATION_TIMEOUT", stage,
                           f"Проверка docker run / nginx -t не завершилась за {VALIDATION_TIMEOUT} с",
                           "Проверьте отклик docker info и нагрузку на узле.")
    status = getattr(exc, "returncode", None)
    stderr = (getattr(exc, "stderr", None) or "")[:8192].lower()
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    if any(s in stderr for s in ("cannot connect to the docker daemon", "is the docker daemon running",
                                 "failed to connect to the docker api", "permission denied while trying to connect",
                                 "error during connect:")):
        return BundleError("NGINX_DOCKER_UNAVAILABLE", stage, "Нет доступа к службе Docker",
                           "Выполните docker info от того же пользователя и проверьте доступ к службе.",
                           returncode=status)
    if stage != "validation":
        return BundleError("NGINX_DOCKER_QUERY_FAILED", stage, "Не удалось получить данные локального проекта",
                           "Проверьте docker info, версию Compose и параметры проекта.", returncode=status)
    if "no such image:" in stderr or "unable to find image" in stderr:
        tag = "nginx:1.27-alpine" if image == "nginx:1.27-alpine" else None
        return BundleError("NGINX_IMAGE_MISSING", stage, "Локальный образ Nginx не найден при --pull=never",
                           "Проверьте образ командой docker image inspect nginx:1.27-alpine --format '{{.Id}}'."
                           if tag else "Проверьте наличие образа Nginx из Compose в docker image ls.",
                           resource=tag, returncode=status)
    if any(s in stderr for s in ("invalid mount config", "mounts denied", "error mounting",
                                 "bind source path does not exist", "error while creating mount source path")):
        return BundleError("NGINX_MOUNT_FAILED", stage, "Docker не смог смонтировать конфигурацию Nginx",
                           "Проверьте доступ Docker к deploy/generated/, node-runtime.conf и triton.conf.",
                           returncode=status)
    if ("nginx: [emerg]" in stderr or "nginx: [alert]" in stderr or
            "nginx: configuration file /etc/nginx/nginx.conf test failed" in stderr):
        return _nginx_error(stderr, status)
    return BundleError("NGINX_VALIDATION_FAILED", stage, "Ошибка при выполнении docker run / nginx -t",
                       "Проверьте журнал Docker на этом узле за время запуска.", returncode=status)


def validate_nginx(root, directory, image, role=None):
    # No application networks, published ports, secrets, or host sysctls.
    readiness = root / "nginx/conf.d/litellm-readiness.conf"
    primary_mount = []
    if role == "primary":
        primary_mount = ["--mount", f"type=bind,src={readiness},dst=/etc/nginx/conf.d/litellm-readiness.conf,readonly"]
    try:
        subprocess.run(["docker", "run", "--rm", "--pull=never", "--network", "none",
            "--mount", f"type=bind,src={root / 'nginx/nginx.conf'},dst=/etc/nginx/nginx.conf,readonly",
            "--mount", f"type=bind,src={directory},dst=/etc/nginx/node-config,readonly",
            "--mount", f"type=bind,src={root / 'nginx/conf.d/node-runtime.conf'},dst=/etc/nginx/conf.d/default.conf,readonly",
            "--mount", f"type=bind,src={root / 'nginx/conf.d/triton.conf'},dst=/etc/nginx/conf.d/triton.conf,readonly",
            *primary_mount,
            "--entrypoint", "nginx", image, "-t"], capture_output=True, check=True, timeout=VALIDATION_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        raise docker_error(exc, "validation", image) from exc


def _mismatch(name, actual, expected):
    reason = "Содержимое файла отличается от ожидаемого"
    hint = "Проверьте целостность поколения. Не изменяйте его файлы вручную."
    if name == "compose.json":
        try:
            saved = json.loads(actual) if isinstance(actual, bytes) else actual
            mounts = saved["services"]["nginx"]["volumes"]
            wanted = expected["services"]["nginx"]["volumes"]
            # Diagnose relocation only if replacing the bind sources alone resolves the difference.
            if (isinstance(mounts, list) and len(mounts) == len(wanted)
                    and all(isinstance(m, dict) and isinstance(m.get("source"), str) for m in mounts)
                    and saved != expected):
                for old, new in zip(mounts, wanted):
                    old["source"] = new["source"]
                if saved == expected:
                    reason = "В compose.json отличаются пути монтирования"
                    hint = "Сверьте pwd -P с путём при первом запуске проекта."
        except (ValueError, TypeError, KeyError, RecursionError):
            pass  # Keep the byte mismatch even when the old overlay is not valid JSON.
    return BundleError("NGINX_BUNDLE_MISMATCH", "compare", reason, hint, resource=name)


def prepare(root, project, role, config, image):
    parent = location(root, project, role)
    content = render(root, role, config)
    metadata = payload(role, project, config, content)
    digest = checksum(metadata)
    target = parent / digest
    spec = overlay(root, target, role, config, digest)
    files = {"default.conf": content,
             "metadata.json": (json.dumps(metadata, sort_keys=True) + "\n").encode(),
             "compose.json": (json.dumps(spec, sort_keys=True) + "\n").encode()}
    directory = f"deploy/generated/<проект>/{role}/"
    with _file_step("staging", "создать каталог роли", directory, write=True):
        parent.mkdir(parents=True, exist_ok=True)
    with _file_step("staging", "подготовить временный каталог", directory, write=True), \
            tempfile.TemporaryDirectory(prefix=".prepare-", dir=parent) as temp:
        staging = Path(temp)
        for name, data in files.items():
            with _file_step("staging", "записать временный файл", name, write=True):
                (staging / name).write_bytes(data)
        validate_nginx(root, staging, image, role)
        with _file_step("compare", "проверить каталог поколения", directory):
            try:
                target.stat()
            except FileNotFoundError:
                exists = False
            else:
                exists = True
        if exists:
            for name in files:
                with _file_step("compare", "прочитать файл поколения", name):
                    actual = (target / name).read_bytes()
                    if actual != (staging / name).read_bytes():
                        raise _mismatch(name, actual, spec)
        else:
            # A failed copy must not leave a partial generation blocking future retries.
            candidate = staging / "bundle"
            with _file_step("copy", "создать каталог поколения", directory, write=True):
                candidate.mkdir(mode=0o700)
            for name in files:
                with _file_step("copy", "скопировать файл поколения", name, write=True):
                    shutil.copy2(staging / name, candidate / name)
            with _file_step("copy", "установить поколение", directory, write=True):
                candidate.rename(target)
    # Only the pointer changes; a running container retains its old generation.
    with _file_step("publish", "записать временный указатель", "current.json", write=True):
        descriptor, temp = tempfile.mkstemp(prefix=".current-", dir=parent)
        try:
            with os.fdopen(descriptor, "w") as stream:
                json.dump({"digest": digest}, stream)
                stream.write("\n")
            with _file_step("publish", "заменить указатель", "current.json", write=True):
                os.replace(temp, parent / "current.json")
        except (OSError, BundleError):
            Path(temp).unlink(missing_ok=True)
            raise
    return Bundle(target, digest, project, role)


def _corrupt(name, reason):
    return BundleError("NGINX_BUNDLE_CORRUPTED", "load", reason,
                       "Проверьте целостность установленного поколения и current.json.", resource=name)


def _read_json(path):
    with _file_step("load", "прочитать файл", path.name):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as exc:
            raise _corrupt(path.name, "Не удалось прочитать JSON") from exc


def load(root, project, role, *, optional=False):
    parent = location(root, project, role)
    pointer = parent / "current.json"
    if optional:
        with _file_step("load", "проверить указатель", "current.json"):
            try:
                pointer.stat()
            except FileNotFoundError:
                return None
    selected = _read_json(pointer)
    if (not isinstance(selected, dict) or set(selected) != {"digest"}
            or not isinstance(selected["digest"], str) or not re.fullmatch(r"[a-f0-9]{64}", selected["digest"])):
        raise _corrupt("current.json", "Некорректный указатель на поколение")
    digest = selected["digest"]
    directory = parent / digest
    metadata = _read_json(directory / "metadata.json")
    if (not isinstance(metadata, dict)
            or set(metadata) != {"version", "role", "project", "sources", "analyzer_url", "config_sha256"}
            or metadata["version"] != 1 or metadata["project"] != project or metadata["role"] != role):
        raise _corrupt("metadata.json", "Метаданные не соответствуют версии, проекту или роли")
    if checksum(metadata) != digest:
        raise _corrupt("metadata.json", "Не совпадает контрольная сумма метаданных")
    with _file_step("load", "прочитать конфигурацию", "default.conf"):
        content = (directory / "default.conf").read_bytes()
    if hashlib.sha256(content).hexdigest() != metadata["config_sha256"]:
        raise _corrupt("default.conf", "Не совпадает контрольная сумма конфигурации")
    try:
        config = NodeConfiguration(tuple(metadata["sources"]), metadata["analyzer_url"])
        expected = overlay(root, directory, role, config, digest)
    except (ValueError, TypeError, AttributeError) as exc:
        raise _corrupt("metadata.json", "Некорректные параметры узла") from exc
    actual = _read_json(directory / "compose.json")
    if actual != expected:
        raise _mismatch("compose.json", actual, expected)
    return Bundle(directory, digest, project, role)
