"""A-side cutover. Only the operator can attest to inspection and ownership across hosts."""
from __future__ import annotations

import getpass
import json
import os
import secrets
import shutil
import sys
import urllib.request
from pathlib import Path

import litellm_pool
from deployment import Context, RemoteConfigError, check_remote_url, setting
from dmz_common import (DB, POOL, ROOT, STATE, Journal, Stack, Stop, confirm, parameters,
                        private_dir, require, run)
from dmz_transfer import export_pool, restore_pool
from setup_codex_lb import update_env_value


def smoke_dialog(opener, url, key):
    # Two client calls only, no client retries or printing response content.
    group = secrets.token_hex(16)
    previous = None
    for stream in (False, True):
        body = {"model": "gpt-6-luna", "stream": stream, "prompt_cache_key": group,
                "input": "Reply with the word ready."}
        if stream:
            body.update(previous_response_id=previous, input="Repeat your previous word.")
        request = urllib.request.Request(url, data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with opener.open(request, timeout=240) as response:
            require(response.status == 200, "Ошибка контрольного запроса")
            if not stream:
                result = json.load(response)
                previous = result.get("id")
                require(previous and result.get("status") == "completed" and result.get("output"),
                        "Первый ответ Responses не завершён")
                continue
            text = done = False
            for line in response:
                if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                    continue
                event = json.loads(line[5:])
                kind = event.get("type")
                require(kind not in {"error", "response.failed", "response.incomplete"}, "Ошибка потока")
                if kind == "response.output_text.delta" and event.get("delta"):
                    text = True
                if kind == "response.completed":
                    done = event.get("response", {}).get("status") == "completed"
            require(text and done, "Неполный ответ SSE")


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
        state = STATE / "state.json"
        fresh = state.exists() and json.loads(state.read_text()).get("fresh")
        self.basic = (os.environ.get("ACTION") == "admit" or
                      (fresh and setting(self.path, "CODEX_LB_MODE") != "remote"))
        self.reload()
        self.journal = Journal("A", self.project, self.path)
        require(self.journal.info.get("url", self.url) == self.url, "Изменился адрес назначения")
        require(self.journal.info.get("role", self.ctx.node_role) == self.ctx.node_role,
                "Верните исходные NODE_ROLE и NODE_CONFIG")

    def reload(self):
        stack = "litellm-presidio" if self.basic else "litellm-presidio-codex-lb"
        ctx = Context(stack=stack, env_file=str(self.path))
        ctx.load_runtime(validate_current=True)
        self.project = ctx.model["name"]
        self.ctx = ctx
        self.command = ctx.command
        self.env = ctx.environment

    def replicas(self, *, stopped=False):
        replicas = self.ids("litellm", stopped=stopped)
        require(len(replicas) == self.ctx.counts["litellm"], "Неверное число реплик LiteLLM")
        return replicas

    def pause_replicas(self):
        self.ctx.guard_role(self.ctx.containers())
        replicas = self.replicas(stopped=True)
        # A client timeout must not cause Docker to SIGKILL a slow shutdown.
        run("docker", "stop", "--timeout=-1", *replicas)
        states = run("docker", "inspect", "--format",
                     "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}", *replicas)
        require(len(states.splitlines()) == len(replicas)
                and all(row in {"exited 0 false", "exited 143 false"} for row in states.splitlines())
                and not self.ids("litellm"), "Не подтверждена штатная остановка всех реплик LiteLLM")
        print("OK: LiteLLM остановлены:", len(replicas), flush=True)

    def resume_replicas(self):
        # Start just the existing containers, never their old Compose dependencies.
        self.ctx.guard_role(self.ctx.containers())
        run("docker", "start", *self.replicas(stopped=True))
        self.ctx.health(self.ctx.start_timeout, {"litellm": self.ctx.counts["litellm"]})

    def check_gateway(self):
        # The replica count stays constant, but the addresses may all have changed.
        count = self.ctx.counts["litellm"]
        try:
            remaining = litellm_pool.wait_for_pool(self.ctx.containers, count, count, self.ctx.start_timeout)
        except TimeoutError as error:
            raise Stop(f"Nginx: не подтверждены маршруты LiteLLM ({error})") from error
        self.ctx.health(remaining)
        print("OK: Nginx -> LiteLLM:", count, flush=True)

    def fresh_destination(self):
        confirm("Предыдущая попытка не завершена. Оставить её тома и восстановить в новую пару?")
        self.compose("rm", "--stop", "--force", DB)
        update_env_value(self.path, "CODEX_LB_RESTORE_ID", secrets.token_hex(16))
        self.reload()

    def test_route(self, action):
        cfg = self.ctx.model["services"]["litellm"]["environment"]
        try:
            check_remote_url(self.url, cfg["HTTPS_PROXY"], cfg["NO_PROXY"])
        except RemoteConfigError as exc:
            raise Stop(str(exc)) from exc
        code = (ROOT / "scripts/dmz_probe.py").read_bytes()
        for index, replica in enumerate(self.replicas(), start=1):
            print(f"LiteLLM {index}: {action}", flush=True)
            # Never put proxy credentials or the service API key in argv.
            run("docker", "exec", "-i", replica, "python", "-", action, self.url, data=code)
            print(f"OK: LiteLLM {index}: {action}", flush=True)

    def admit(self):
        """Check the route from a GLM-only A, without touching a previous pool."""
        self.journal.expect("new")
        self.ctx.guard("preflight")
        self.ctx.guard("mutation")
        self.ctx.health()
        for service in (POOL, DB):
            require(not self.ids(service, True), "Обнаружен старый пул, используйте export")
        for name in ("codex-lb-data", "codex-lb-pgdata"):
            require(not run("docker", "volume", "ls", "-q", "--filter",
                            f"label=com.docker.compose.project={self.project}",
                            "--filter", "label=com.docker.compose.volume=" + name),
                    "Найдены тома пула, используйте перенос")
        self.test_route("check")
        confirm("Это новый стенд без прежних подписок, ИБ подтверждает инспекцию обоих направлений?")
        self.journal.save("admitted", fresh=True, url=self.url, role=self.ctx.node_role)
        print("OK: на C выполните ACTION=initialize")

    def export(self):
        self.journal.expect("new", "local", "pausing", "freezing", "dumped")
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
            confirm("Копия готова, весь вход закрыт, запросы завершены, остановить все LiteLLM (GPT и GLM)?")
            self.journal.save("pausing", transfer=secrets.token_hex(16), url=self.url, role=self.ctx.node_role)
        else:
            require(os.environ.get("CHECK_ONLY") != "1", "Выгрузка уже началась")
            confirm("Весь вход по-прежнему закрыт, запросы завершены, продолжить перенос?")
        if self.journal.phase == "pausing":
            self.pause_replicas()
            self.drain()
            self.journal.save("freezing")
        elif self.journal.phase == "freezing":
            # An interruption can leave the source still running after the checkpoint.
            require(not self.ids("litellm"), "LiteLLM снова запущен, проверьте состояние A")
            if self.ids(POOL):
                self.drain()
        if self.journal.phase == "freezing":
            self.stop_pool()
            digest = export_pool(self, "to-c")
            self.journal.save("dumped", digest=digest)
        # Remove only the two containers, without their named volumes. Otherwise
        # they would be orphans and could be restarted with a stale OAuth state.
        self.compose("rm", "--stop", "--force", POOL, DB)
        require(not self.ids(POOL, True) and not self.ids(DB, True), "Остались контейнеры пула")
        self.resume_replicas()
        self.journal.save("exported")
        print("OK: to-c.dmz.tar SHA-256:", self.journal.info["digest"], "Далее на C: ACTION=import")

    def switch(self, remote):
        if remote:
            self.basic = False
            update_env_value(self.path, "CODEX_LB_BASE_URL", self.url)
        update_env_value(self.path, "CODEX_LB_MODE", "remote" if remote else "local")
        self.reload()
        require(self.ctx.remote == remote, "Не удалось сменить размещение пула")
        self.ctx.guard_role(self.ctx.containers())
        self.up("litellm", recreate=True)
        self.up("nginx", recreate=True)
        self.check_gateway()

    def activate(self):
        self.journal.expect("exported", "activating", "admitted")
        require(not self.ids(POOL, True) and not self.ids(DB, True), "На A найден местный пул")
        if self.journal.info.get("fresh"):
            require(setting(self.path, "CODEX_LB_API_KEY") not in {"", "***"}, "Нужен ключ нового пула C")
        else:
            self.test_route("catalog")
        confirm("Проверены подписки C, исходный пул не запускался, вход пока закрыт?")
        self.journal.save("activating")
        self.switch(True)
        self.test_route("catalog")
        self.journal.save("remote")
        print("OK: remote. До открытия проверьте политику, GLM, GPT и SSE по инструкции")

    def health(self):
        self.journal.expect("remote")
        require(self.ctx.remote, "Ожидается remote")
        self.ctx.health()
        self.test_route("catalog")

    def smoke(self):
        self.health()
        require(sys.stdin.isatty(), "Требуется интерактивный терминал")
        confirm("Отправить два реальных синтетических запроса gpt-6-luna через локальный LiteLLM?")
        key = getpass.getpass("Временный пользовательский ключ LiteLLM: ")
        require(key and key != setting(self.path, "LITELLM_MASTER_KEY"), "Нужен пользовательский ключ")
        port = int(setting(self.path, "LITELLM_PORT") or "4000")
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        smoke_dialog(opener, f"http://127.0.0.1:{port}/v1/responses", key)
        print("OK: Responses и продолжение SSE. Сверьте Up WS и reuse на C отдельно.")

    def quiesce(self):
        """Stop A's clients before draining an already started C. No cross-host RPC."""
        self.journal.expect("exported", "activating", "remote", "quiescing")
        require(not self.ids(POOL, True) and not self.ids(DB, True), "На A найден местный пул")
        confirm("Пул на C уже запускался, весь вход закрыт, запросы завершены, остановить LiteLLM (GPT и GLM)?")
        self.journal.save("quiescing")
        self.pause_replicas()
        self.journal.save("quiesced")
        action = "stop" if self.journal.info.get("fresh") else "rollback"
        print("OK: оставьте A закрытым. Далее на C: ACTION=" + action)

    def rollback(self):
        require(self.journal.phase not in {"activating", "remote", "quiescing"},
                "Сначала выполните ACTION=quiesce на A, затем остановите пул на C")
        if self.journal.phase == "quiesced":
            require(not self.ids("litellm"), "LiteLLM снова запущен, проверьте состояние A")
        if self.journal.info.get("fresh"):
            self.journal.expect("quiesced", "admitted", "resuming")
            confirm("Вход закрыт, новый пул C остановлен, вернуть базовый GLM без GPT?")
            self.journal.save("resuming")
            self.basic = True
            self.switch(False)
            self.journal.save("admitted")
            return
        self.journal.expect("pausing", "freezing", "dumped", "exported", "quiesced",
                            "returning", "restoring", "restored", "resuming")
        confirm("Вход закрыт, запросы завершены и пул на C остановлен?")
        if self.journal.phase == "pausing":
            self.one(POOL)
            self.one(DB)
            self.resume_replicas()
            self.check_gateway()
            self.journal.save("local")
            return
        if self.journal.phase == "exported":
            reply = input("Был хотя бы один запуск пула на C? [yes/never]: ")
            require(reply == "never", "После запуска C сначала выполните ACTION=quiesce на A")
            self.journal.save("resuming")
        if self.journal.phase == "quiesced":
            self.journal.save("returning")
        if self.journal.phase == "returning":
            # A new volume pair keeps the stale local state untouched.
            update_env_value(self.path, "CODEX_LB_RESTORE_ID", self.journal.info["transfer"])
            update_env_value(self.path, "CODEX_LB_MODE", "local")
            self.reload()
        if self.journal.phase in {"returning", "restoring"}:
            restore_pool(self, "to-a", input("SHA-256 результата rollback с C: ").strip())
        self.journal.save("resuming")
        self.up(DB)
        self.up(POOL, recreate=True)
        self.switch(False)
        self.journal.save("local")
        print("OK: local. Проверьте каталог и контрольный диалог перед открытием входа")
