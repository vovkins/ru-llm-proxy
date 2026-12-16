"""Stopped-pool transfer. Never restore over a live or previously populated destination."""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from dmz_common import DB, POOL, VERSION, checksum, require

FILES = ("database.dump", "data.tar")
KEY = "encryption.key"
MAX_AGE = 24 * 3600

# The stock image runs as the owner of the volume. No host paths from
# the source archive are ever passed to Docker or extracted on the host.
SAVE_DATA = """
import pathlib, sys, tarfile
root = pathlib.Path('/var/lib/codex-lb')
with tarfile.open(fileobj=sys.stdout.buffer, mode='w|') as out:
    for entry in root.iterdir():
        out.add(entry, arcname=entry.name)
"""
LOAD_DATA = """
import pathlib, sys, tarfile, shutil
root = pathlib.Path('/var/lib/codex-lb')
if any(root.iterdir()):
    raise ValueError('volume not empty')
with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as source:
    for member in source:
        target = root / member.name
        if not target.resolve().is_relative_to(root) or not (member.isdir() or member.isreg()):
            raise ValueError('invalid member')
        if member.isdir():
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with target.open('xb') as out:
                target.chmod(0o600)
                shutil.copyfileobj(source.extractfile(member), out)
"""


def validate_volume(path):
    seen = set()
    key = False
    with tarfile.open(path, "r:") as tar:
        for member in tar:
            name = Path(member.name)
            require(not name.is_absolute() and name.parts and ".." not in name.parts
                    and name not in seen and (member.isdir() or member.isreg()),
                    "Неверный путь, тип или дубликат в архиве тома")
            seen.add(name)
            if member.name == KEY:
                key = member.isreg() and member.size > 0
    require(key, "Отсутствует штатный encryption.key")


def data_command(stack, script, **kwargs):
    stack.compose("run", "--rm", "--pull", "never", "--no-deps", "-T", "--entrypoint",
                  "python", POOL, "-c", script, timeout=1800, **kwargs)


def export_pool(stack, direction):
    target = stack.folder / (direction + ".dmz.tar")
    require(not target.exists(), "Сначала уберите предыдущий файл переноса")
    require(not stack.ids(POOL), "Пул должен быть остановлен")
    inventory = stack.inventory()
    with tempfile.TemporaryDirectory(dir=stack.folder) as tmp:
        work = Path(tmp)
        with (work / FILES[0]).open("xb") as stream:
            stack.compose("exec", "-T", DB, "pg_dump", "-Fc", "--no-owner", "--no-acl",
                          "-U", "codex_lb", "codex_lb", stdout=stream, timeout=1800)
        with (work / FILES[1]).open("xb") as stream:
            data_command(stack, SAVE_DATA, stdout=stream)
        validate_volume(work / FILES[1])
        manifest = dict(format=1, direction=direction, version=VERSION, postgres=16, stopped=True,
                        created=int(time.time()), inventory=inventory, transfer=stack.journal.info["transfer"],
                        sha256={name: checksum(work / name) for name in FILES})
        (work / "manifest.json").write_text(json.dumps(manifest))
        archive = work / target.name
        with tarfile.open(archive, "w") as out:
            for name in ("manifest.json", *FILES):
                out.add(work / name, arcname=name)
        archive.chmod(0o600)
        require(not stack.ids(POOL), "Во время выгрузки был запущен пул")
        os.link(archive, target)
    return checksum(target)


def unpack(archive, work, direction, transfer=None):
    with tarfile.open(archive, "r:") as tar:
        for name in ("manifest.json", *FILES):
            member = tar.next()
            require(member and member.name == name and member.isreg() and member.size > 0,
                    "Неверный состав архива")
            if name == "manifest.json":
                require(member.size < 4096, "Ошибочный манифест")
                meta = json.load(tar.extractfile(member))
                require(isinstance(meta, dict) and meta["format"] == 1 and meta["direction"] == direction
                        and meta["stopped"] is True and meta["postgres"] == 16 and meta["version"] == VERSION
                        and re.fullmatch("[0-9a-f]{32}", meta["transfer"])
                        and (not transfer or meta["transfer"] == transfer)
                        and 0 <= time.time() - meta["created"] < MAX_AGE,
                        "Несовместимая, чужая или устаревшая выгрузка")
            else:
                require(shutil.disk_usage(work).free > member.size, "Недостаточно места для распаковки")
                with (work / name).open("xb") as f:
                    shutil.copyfileobj(tar.extractfile(member), f)
                require(checksum(work / name) == meta["sha256"][name], "Не совпала SHA-256")
        require(tar.next() is None, "Лишние файлы в архиве")
    validate_volume(work / FILES[1])
    return meta


def restore_pool(stack, direction, expected_digest):
    path = stack.folder / (direction + ".dmz.tar")
    require(path.is_file() and not path.is_symlink() and not path.stat().st_mode & 0o077
            and path.stat().st_uid == os.getuid(), "Проверьте файл переноса и права 0600")
    require(len(expected_digest) == 64 and secrets.compare_digest(checksum(path), expected_digest),
            "SHA-256 не совпадает с результатом экспорта")
    if stack.journal.phase == "restoring":
        require(stack.journal.info["digest"] == expected_digest, "Нужен тот же архив")
    require(not stack.ids(POOL, stopped=True), "Назначение уже содержит контейнер пула")
    with tempfile.TemporaryDirectory(dir=stack.folder) as tmp:
        work = Path(tmp)
        meta = unpack(path, work, direction, stack.journal.info.get("transfer"))
        if stack.journal.phase == "restoring":
            stack.fresh_destination()
        stack.journal.save("restoring", transfer=meta["transfer"], inventory=meta["inventory"],
                           digest=expected_digest)
        stack.up(DB)
        require(stack.sql("SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace") == "0",
                "Целевая БД не пуста. Автоматическая перезапись запрещена")
        with (work / FILES[0]).open("rb") as stream:
            stack.compose("exec", "-T", DB, "pg_restore", "--single-transaction", "--exit-on-error",
                          "--no-owner", "--no-privileges", "-U", "codex_lb", "-d", "codex_lb",
                          stdin=stream, timeout=1800)
        stack.verify_inventory()
        with (work / FILES[1]).open("rb") as stream:
            data_command(stack, LOAD_DATA, stdin=stream)
        stack.journal.save("restored")
