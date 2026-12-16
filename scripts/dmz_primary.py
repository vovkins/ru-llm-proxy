"""A-side cutover. Only the operator can attest to inspection and ownership across hosts."""
from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

from deployment import Context, check_remote_url, setting
from dmz_common import (DB, POOL, ROOT, Journal, Stack, confirm, parameters,
                        private_dir, require, run)
from dmz_transfer import export_pool, restore_pool
from setup_codex_lb import update_env_value


class Primary(Stack):
    services = ("nginx", "litellm", DB, POOL)

    def __init__(self):
        target = parameters(ROOT / ".env.dmz-target", {"CODEX_LB_BASE_URL", "DMZ_TRANSFER_DIR"})
        self.folder = private_dir(Path(target["DMZ_TRANSFER_DIR"]))
        self.url = target["CODEX_LB_BASE_URL"]
        os.environ["TOPOLOGY"] = "production"
        require(os.getenv("NODE_ROLE") in {None, "primary"}, "Запустите на A, не на compute")
        self.path = Path(os.environ.get("ENV_FILE", ".env"))
        require(self.path.is_file() and not self.path.is_symlink(), "Нужен действующий ENV_FILE на A")
        self.reload()
        self.journal = Journal("A", self.project, self.path)
        require(self.journal.info.get("url", self.url) == self.url, "Изменился адрес назначения")

    def reload(self):
        ctx = Context(stack="litellm-presidio-codex-lb", env_file=str(self.path))
        ctx.load_runtime(validate_current=True)
        self.project = ctx.model["name"]
        self.ctx = ctx
        self.command = ctx.command
        self.env = ctx.environment

    def replicas(self):
        replicas = self.ids("litellm")
        require(len(replicas) == self.ctx.counts["litellm"], "Неверное число реплик LiteLLM")
        return replicas

    def test_route(self, action):
        cfg = self.ctx.model["services"]["litellm"]["environment"]
        check_remote_url(self.url, cfg["HTTPS_PROXY"], cfg["NO_PROXY"])
        code = (ROOT / "scripts/dmz_probe.py").read_bytes()
        for index, replica in enumerate(self.replicas(), start=1):
            print(f"LiteLLM {index}: {action}", flush=True)
            # Never put proxy credentials or the service API key in argv.
            run("docker", "exec", "-i", replica, "python", "-", action, self.url, data=code)
            print(f"OK: LiteLLM {index}: {action}", flush=True)

    def export(self):
        self.journal.expect("new", "local", "freezing", "dumped")
        require(not self.ctx.remote, "Нужен исходный local")
        if self.journal.phase in {"new", "local"}:
            self.ctx.guard("preflight")
            self.ctx.guard("mutation")
            self.ctx.health()
            self.inventory()
            size = int(self.sql("SELECT pg_database_size(current_database())"))
            require(shutil.disk_usage(self.folder).free > 3 * size, "Недостаточно места для выгрузки БД")
            self.test_route("check")
            if os.environ.get("CHECK_ONLY") == "1":
                print("OK: только проверка, инспекцию подтверждает ИБ; пул не тронут")
                return
            require(not (self.folder / "to-c.dmz.tar").exists(), "Уберите предыдущий архив")
            confirm("ИБ подтверждает инспекцию запроса и ответа, включая поздние события SSE?")
            confirm("Резервная копия готова, вход закрыт, запросы завершены, можно остановить GPT?")
            self.drain()
            self.journal.save("freezing", transfer=secrets.token_hex(16), url=self.url)
        else:
            require(os.environ.get("CHECK_ONLY") != "1", "Выгрузка уже началась")
        if self.journal.phase == "freezing":
            self.stop_pool()
            digest = export_pool(self, "to-c")
            self.journal.save("dumped", digest=digest)
        # Remove only the two containers, without their named volumes. Otherwise
        # they would be orphans and could be restarted with a stale OAuth state.
        self.compose("rm", "--stop", "--force", POOL, DB)
        require(not self.ids(POOL, True) and not self.ids(DB, True), "Остались контейнеры пула")
        self.journal.save("exported")
        print("OK: to-c.dmz.tar SHA-256:", self.journal.info["digest"], "Далее на C: ACTION=import")

    def switch(self, remote):
        if remote:
            update_env_value(self.path, "CODEX_LB_BASE_URL", self.url)
        update_env_value(self.path, "CODEX_LB_MODE", "remote" if remote else "local")
        self.reload()
        require(self.ctx.remote == remote, "Не удалось сменить размещение пула")
        self.ctx.guard_role(self.ctx.containers())
        self.up("litellm", recreate=True)
        self.up("nginx", recreate=True)
        self.ctx.health(self.ctx.start_timeout)

    def activate(self):
        self.journal.expect("exported", "activating")
        require(not self.ids(POOL, True) and not self.ids(DB, True), "На A найден местный пул")
        self.test_route("catalog")
        confirm("Проверены подписки C, исходный пул не запускался, вход пока закрыт?")
        self.journal.save("activating")
        self.switch(True)
        self.test_route("catalog")
        self.journal.save("remote")
        print("OK: remote. До открытия проверьте политику, GLM, GPT и SSE по инструкции")

    def rollback(self):
        self.journal.expect("freezing", "dumped", "exported", "activating", "remote",
                            "returning", "restored", "resuming")
        confirm("Вход закрыт, запросы завершены и пул на C остановлен?")
        if self.journal.phase in {"exported", "activating", "remote"}:
            fresh = self.journal.phase != "exported"
            if not fresh:
                reply = input("Был хотя бы один запуск пула на C? [yes/never]: ")
                require(reply in {"yes", "never"}, "Требуется подтверждение состояния C")
                fresh = reply == "yes"
            self.journal.save("returning" if fresh else "resuming")
        if self.journal.phase == "returning":
            # A new volume pair keeps the stale local state untouched.
            update_env_value(self.path, "CODEX_LB_RESTORE_ID", self.journal.info["transfer"])
            update_env_value(self.path, "CODEX_LB_MODE", "local")
            self.reload()
            restore_pool(self, "to-a", input("SHA-256 результата rollback с C: ").strip())
        self.journal.save("resuming")
        self.up(DB)
        self.up(POOL, recreate=True)
        self.switch(False)
        self.journal.save("local")
        print("OK: local. Проверьте каталог и контрольный диалог перед открытием входа")
