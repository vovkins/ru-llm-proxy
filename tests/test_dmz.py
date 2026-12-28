"""Offline contracts for the two operator terminals. No production state or subscriptions."""
import io
import json
import os
import shlex
import shutil
import ssl
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock, call

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dmz_common as common
import dmz_primary as primary
import dmz_probe
import dmz_server as server
import dmz_transfer as transfer


def config():
    values = (ROOT / "deploy/dmz.env.example").read_text().splitlines()
    return dict(line.split("=", 1) for line in values if line and not line.startswith("#"))


def test_documented_c_files_run_without_a_checkout(tmp_path):
    doc = (ROOT / "docs/dmz.md").read_text()
    archive = next(line for line in doc.splitlines() if line.startswith("git archive "))
    for path in shlex.split(archive)[5:]:
        assert not Path(path).is_absolute() and ".." not in Path(path).parts
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, tmp_path / path)
    values = config()
    values["DMZ_TRANSFER_DIR"] = str(tmp_path / "exchange")
    values.update({key: "sha256:" + "0"*64 for key in server.IMAGES})
    (tmp_path / ".env.dmz").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    result = subprocess.run(["make", "dmz", "ACTION=invalid"], cwd=tmp_path, text=True, capture_output=True)
    assert result.returncode != 0 and "prepare" in result.stderr and "import" in result.stderr
    assert not (tmp_path / "deploy/generated/dmz/db.password").exists()


def single_ip_config():
    return {**config(), "DMZ_API_PORT": "2455",
            "DMZ_API_HOST": "192.0.2.40", "DMZ_ADMIN_HOST": "192.0.2.40",
            "DMZ_API_BIND_IP": "192.0.2.40", "DMZ_ADMIN_BIND_IP": "192.0.2.40"}


@pytest.mark.parametrize("single_ip", [False, True])
def test_dmz_model_has_no_public_db_pool_or_credentials(single_ip):
    settings = single_ip_config() if single_ip else config()
    env = dict(os.environ, **settings, DMZ_DB_PASSWORD="synthetic")
    command = ["docker", "compose", "--env-file", os.devnull, "-f", "docker-compose.dmz.yml",
               "--profile", "admission", "config", "--format", "json"]
    services = json.loads(subprocess.check_output(command, cwd=ROOT, env=env))["services"]
    assert {s["image"] for s in services.values()} == set(server.IMAGES.values())
    assert all(s["pull_policy"] == "never" and "build" not in s for s in services.values())
    assert {n for n, s in services.items() if s.get("ports")} == {"nginx"}
    published = {p["target"]: (p["host_ip"], p["published"]) for p in services["nginx"]["ports"]}
    assert published == {
        8443: ("192.0.2.40", "2455" if single_ip else "443"),
        9443: ("192.0.2.40" if single_ip else "192.0.2.41", "443"),
    }
    assert not services["probe"].get("environment")
    assert services["probe"]["restart"] == "no"
    assert set(services["probe"]["networks"]) == {"api"}
    assert set(services[common.DB]["networks"]) == {"database"}
    pool = services[common.POOL]["environment"]
    assert pool["CODEX_LB_HTTP_RESPONSES_SESSION_BRIDGE_ENABLED"] == "true"
    assert "CODEX_LB_UPSTREAM_STREAM_TRANSPORT" not in pool
    assert "CODEX_LB_API_KEY" not in pool


@pytest.mark.parametrize("key,value", [
    ("DMZ_API_HOST", "foo;return 200;"), ("DMZ_ADMIN_HOST", "codex-dmz.example.org"),
    ("DMZ_ADMIN_BIND_IP", "192.0.2.40"), ("DMZ_API_BIND_IP", "0.0.0.0"),
    ("DMZ_ALLOWED_ADMIN_IPS", "0.0.0.0/0"), ("DMZ_ALLOWED_PROXY_IPS", "all;"),
])
def test_invalid_access_rules_rejected(key, value):
    with pytest.raises((ValueError, common.Stop)):
        server.render({**config(), key: value}, False)


@pytest.mark.parametrize("key,value", [
    ("DMZ_API_PORT", "443"),
    ("DMZ_API_PORT", "8443"),
    ("DMZ_ADMIN_BIND_IP", "192.0.2.41"),
    ("DMZ_API_HOST", "192.0.2.41"),
    ("DMZ_API_HOST", "pool.example.org:2455"),
    ("DMZ_ADMIN_HOST", "admin.example.org;"),
])
def test_single_ip_requires_both_hosts_on_the_same_ipv4_and_separate_ports(key, value):
    with pytest.raises(common.Stop):
        server.render({**single_ip_config(), key: value}, False)


def certificate_config(tmp_path, api, admin, san, cn):
    cert, key = tmp_path / "server.crt", tmp_path / "server.key"
    extensions = ["-addext", f"subjectAltName={san}"] if san else []
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={cn}", *extensions,
                    "-addext", "basicConstraints=critical,CA:FALSE", "-keyout", str(key),
                    "-out", str(cert)], check=True, capture_output=True)
    return {**single_ip_config(), "DMZ_API_HOST": api, "DMZ_ADMIN_HOST": admin,
            "DMZ_TLS_CERT_FILE": str(cert), "DMZ_TLS_KEY_FILE": str(key),
            "DMZ_CA_FILE": str(cert)}


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL CLI not installed")
@pytest.mark.parametrize("api,admin,san", [
    ("192.0.2.40", "192.0.2.40", "IP:192.0.2.40"),
    ("pool.example.org", "admin.example.org", "DNS:pool.example.org,DNS:admin.example.org"),
    ("pool.example.org", "admin.example.org", "DNS:*.example.org"),
])
def test_single_ip_certificate_and_gateway(tmp_path, api, admin, san):
    config = certificate_config(tmp_path, api, admin, san, cn="unused.invalid")
    server.check_tls(config)
    gateway = server.render(config, False)
    front, panel = gateway.split("listen 9443")
    assert f"if ($host != {api})" in front
    assert f"if ($host != {admin})" in panel
    with pytest.raises(ssl.SSLCertVerificationError):
        server.check_tls({**config, "DMZ_API_HOST": "192.0.2.41"})
    with pytest.raises(ssl.SSLCertVerificationError):
        server.check_tls({**config, "DMZ_ADMIN_HOST": "wrong.invalid"})


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL CLI not installed")
@pytest.mark.parametrize("san", [None, "IP:192.0.2.40", "DNS:pool.example.org", "DNS:admin.example.org"])
def test_both_dns_names_require_san_even_when_common_name_matches(tmp_path, san):
    config = certificate_config(tmp_path, "pool.example.org", "admin.example.org", san, cn="*.example.org")
    with pytest.raises(ssl.SSLCertVerificationError):
        server.check_tls(config)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="OpenSSL CLI not installed")
def test_certificate_without_common_name_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(ssl, "HAS_NEVER_CHECK_COMMON_NAME", False)
    config = certificate_config(tmp_path, "192.0.2.40", "192.0.2.40", "IP:192.0.2.40", cn="*.example.org")
    server.check_tls(config)
    with pytest.raises(ssl.SSLCertVerificationError):
        server.check_tls({**config, "DMZ_ADMIN_HOST": "admin.example.org"})


def test_route_error_explains_allowed_ports_without_printing_secrets():
    host = object.__new__(primary.Primary)
    host.url = "https://pool.example.org:8080/v1?secret"
    host.ctx = Mock(model={"services": {"litellm": {"environment": {
        "HTTPS_PROXY": "http://user:secret@proxy", "NO_PROXY": ""}}}})
    with pytest.raises(common.Stop, match="fqdn:2455") as error:
        host.test_route("check")
    assert "secret" not in str(error.value)


def test_api_surface_and_temporary_backend():
    gateway = server.render(config(), False)
    api, admin = gateway.split("listen 9443")
    assert "allow 192.0.2.5/32;\n    deny all;" in api
    assert "allow 192.0.2.6/32;" in admin
    assert "proxy_buffering off;" in api and "proxy_next_upstream off;" in api
    assert api.count("location = /v1/") == api.count("Bearer ") == 3
    assert "return 404" in api and "http://probe:" not in gateway
    probe = server.render(config(), True)
    assert "http://probe:2455" in probe and "Bearer " not in probe


def test_buffered_events_cannot_pass_admission():
    client = Mock()
    client.post.side_effect = lambda url, json: Mock(status_code=200, json=lambda: {"nonce": json["input"]})

    def buffered(method, url, json):
        from contextlib import nullcontext
        lines = ["data: " + json["input"], "data: DMZ-LATE-" + json["input"], "data: [DONE]"]
        return nullcontext(Mock(status_code=200, headers={"content-type": "text/event-stream"},
                                iter_lines=lambda: lines))

    client.stream.side_effect = buffered
    with pytest.raises(ValueError, match="mismatch"):
        dmz_probe.probe(client, "https://test/v1")


@pytest.mark.parametrize("origin,rule", [
    ("192.0.2.40:2455", "192.0.2.40:2455"),
    ("192.0.2.40:2455", "db, https://192.0.2.40:2455 ,redis"),
    ("192.0.2.40:2455", "https://192.0.2.40:443"),
    ("192.0.2.40:2455", "all://192.0.2.40"),
    ("192.0.2.40:2455", "192.0.2.0/24"),
    ("pool.example.org", "https://POOL.example.org/v1"),
    ("pool.example.org:443", "all://pool.example.org:443"),
    ("pool.example.org", ".example.org"),
    ("pool.example.org", "https://"),
    ("pool.example.org", "https://pool.example.org:bad"),
])
def test_remote_probe_and_operator_reject_bypass_before_io(monkeypatch, origin, rule):
    from deployment import DeploymentError

    url, proxy = f"https://{origin}/v1", "http://proxy:3128"
    with pytest.raises(DeploymentError, match="NO_PROXY"):
        primary.check_remote_url(url, proxy, rule)
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("https_proxy", proxy)
    monkeypatch.setenv("no_proxy", rule)
    httpx = MagicMock()
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    with pytest.raises(ValueError, match="mismatch"):
        dmz_probe.remote("check", url)
    httpx.Client.assert_not_called()


@pytest.mark.parametrize("origin,rule", [
    ("192.0.2.40:2455", "localhost,127.0.0.1,db,redis,presidio-analyzer,litellm,nginx,codex-lb,codex-lb-db"),
    ("192.0.2.40:2455", "192.0.2.40:443,192.0.3.0/24,https://192.0.2.41:2455"),
    ("192.0.2.40:2455", "http://192.0.2.40:2455,all://192.0.2.40:8080"),
    ("pool.example.org", "https://other.example.org,all://pool.example.org:2455,192.0.2.0/24"),
])
def test_remote_allows_unrelated_exclusions(monkeypatch, origin, rule):
    url, proxy = f"https://{origin}/v1", "http://proxy:3128"
    primary.check_remote_url(url, proxy, rule)
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setenv("https_proxy", proxy)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", rule)
    httpx = MagicMock()
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    monkeypatch.setattr(dmz_probe, "probe", Mock())
    dmz_probe.remote("check", url)
    assert "proxy" not in httpx.Client.call_args.kwargs
    assert httpx.Client.call_args.kwargs["trust_env"] is True
    dmz_probe.probe.assert_called_once_with(httpx.Client.return_value.__enter__.return_value, url)


@pytest.mark.parametrize("action", ["check", "catalog"])
def test_probe_rejects_direct_transport_even_if_no_proxy_looks_safe(monkeypatch, action):
    for key in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(key, "http://proxy:3128")
    monkeypatch.setenv("no_proxy", "localhost")
    httpx = MagicMock()
    client = httpx.Client.return_value.__enter__.return_value
    client._transport_for_url.return_value = client._transport
    monkeypatch.setitem(sys.modules, "httpx", httpx)
    with pytest.raises(ValueError, match="mismatch"):
        dmz_probe.remote(action, "https://192.0.2.40:2455/v1")
    client.get.assert_not_called()
    client.post.assert_not_called()


def test_journal_is_bound_to_the_local_project(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "STATE", tmp_path)
    with common.locked():
        journal = common.Journal("C", "test", tmp_path)
        journal.save("serving")
        with pytest.raises(common.Stop), common.locked():
            pass
    with pytest.raises(common.Stop):
        common.Journal("C", "other", tmp_path)
    with pytest.raises(common.Stop):
        common.Journal("C", "test", tmp_path).expect("new", "prepared")


def fake_pool(tmp_path, member="encryption.key"):
    def dump(*args, stdout, **kwargs):
        if args[0] == "exec":
            stdout.write(b"synthetic database")
        else:
            with tarfile.open(fileobj=stdout, mode="w") as tar:
                info = tarfile.TarInfo(member)
                info.size = 4
                tar.addfile(info, io.BytesIO(b"fake"))
    stack = Mock(folder=tmp_path)
    stack.ids.return_value = []
    stack.compose.side_effect = dump
    stack.inventory.return_value = "2|1|t"
    stack.journal.info = {"transfer": "e" * 32}
    return stack


@pytest.mark.parametrize("member", ["../out", "/absolute", "file-but-no-key"])
def test_invalid_volume_never_published(tmp_path, member):
    with pytest.raises(common.Stop):
        transfer.export_pool(fake_pool(tmp_path, member), "to-c")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("direction", ["to-c", "to-a"])
def test_interruption_after_archive_link_requires_operator_reconciliation(tmp_path, direction):
    stack = fake_pool(tmp_path)
    original = transfer.export_pool(stack, direction)
    # The process died between publishing the file and committing the phase.
    with pytest.raises(common.Stop, match="предыдущий файл"):
        transfer.export_pool(stack, direction)
    archive = tmp_path / (direction + ".dmz.tar")
    unconfirmed = tmp_path / "unconfirmed"
    unconfirmed.mkdir(mode=0o700)
    previous = archive.rename(unconfirmed / archive.name)
    assert transfer.export_pool(stack, direction) == common.checksum(archive)
    assert previous.stat().st_ino != archive.stat().st_ino and common.checksum(previous) == original


def test_low_space_stops_before_freezing_or_writing_to_destination(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    stack = fake_pool(tmp_path)
    digest = transfer.export_pool(stack, "to-c")
    stack.journal.phase = "prepared"
    monkeypatch.setattr(shutil, "disk_usage", lambda _: Mock(free=1))
    with pytest.raises(common.Stop, match="Недостаточно места"):
        host.export()
    host.stop_pool.assert_not_called()
    with pytest.raises(common.Stop, match="Недостаточно места"):
        transfer.restore_pool(stack, "to-c", digest)
    stack.up.assert_not_called()


def test_probe_has_a_deadline_even_while_busy(monkeypatch):
    connection = Mock()

    class Listener:
        def __init__(self, *_):
            pass

        def __enter__(self):
            return connection

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(dmz_probe.http.server, "ThreadingHTTPServer", Listener)
    monkeypatch.setattr(dmz_probe.time, "monotonic", Mock(side_effect=[0, 1, 1799, 1800]))
    dmz_probe.serve()
    assert connection.handle_request.call_count == 2


def test_package_requires_matching_direction_age_and_content(tmp_path, monkeypatch):
    stack = fake_pool(tmp_path)
    digest = transfer.export_pool(stack, "to-c")
    archive = tmp_path / "to-c.dmz.tar"
    assert archive.stat().st_mode & 0o777 == 0o600 and digest == common.checksum(archive)
    result = transfer.unpack(archive, tmp_path, "to-c")
    assert result["transfer"] == stack.journal.info["transfer"]
    with pytest.raises(common.Stop):
        transfer.unpack(archive, tmp_path, "to-a")
    with pytest.raises(common.Stop):
        transfer.unpack(archive, tmp_path, "to-c", "d" * 32)
    other = tmp_path / "other"
    other.mkdir()
    archive.write_bytes(archive.read_bytes().replace(b"synthetic database", b"corrupted database"))
    with pytest.raises(common.Stop, match="SHA-256"):
        transfer.unpack(archive, other, "to-c")
    monkeypatch.setattr(time, "time", lambda: result["created"] + 86401)
    with pytest.raises(common.Stop, match="устаревшая"):
        transfer.unpack(archive, other, "to-c")


def test_never_overwrite_a_live_pool(tmp_path):
    stack = fake_pool(tmp_path)
    digest = transfer.export_pool(stack, "to-c")
    stack.ids.return_value = ["already-running"]
    with pytest.raises(common.Stop):
        transfer.restore_pool(stack, "to-c", digest)
    stack.up.assert_not_called()


def fake_primary(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "STATE", tmp_path)
    host = primary.Primary.__new__(primary.Primary)
    host.journal = common.Journal("A", "test-a", tmp_path)
    host.folder = tmp_path
    host.ctx = Mock(remote=False, node_role="primary", counts={"litellm": 2})
    host.sql = Mock(return_value="4096")
    host.inventory = Mock(return_value="2|1|t")
    host.url = "https://pool.example.org/v1"
    host.test_route = Mock()
    host.pause_replicas = Mock()
    host.resume_replicas = Mock()
    host.check_gateway = Mock()
    host.drain = Mock()
    host.stop_pool = Mock()
    host.switch = Mock()
    host.ids = Mock(return_value=[])
    return host


@pytest.mark.parametrize("reason", ["check-only", "proxy", "inspection", "downtime"])
def test_no_downtime_on_failed_admission(tmp_path, monkeypatch, reason):
    host = fake_primary(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    if reason == "check-only":
        monkeypatch.setenv("CHECK_ONLY", "1")
        host.export()
    else:
        monkeypatch.delenv("CHECK_ONLY", raising=False)
        if reason == "proxy":
            host.test_route.side_effect = common.Stop("tls")
        if reason == "inspection":
            monkeypatch.setattr("builtins.input", lambda prompt: "no")
        if reason == "downtime":
            answers = iter(["yes", "no"])
            monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
        with pytest.raises(common.Stop):
            host.export()
    host.pause_replicas.assert_not_called()
    host.drain.assert_not_called()
    host.stop_pool.assert_not_called()
    assert host.journal.phase == "new"


@pytest.mark.parametrize("outcome", ["accepted", "missing", "timeout", "killed", "oom", "running"])
def test_pause_targets_only_the_expected_replicas(tmp_path, monkeypatch, outcome):
    host = fake_primary(tmp_path, monkeypatch)
    del host.pause_replicas
    replicas = ["first", "second"] if outcome != "missing" else ["first"]
    host.ids.side_effect = [replicas, ["second"] if outcome == "running" else []]
    state = {"killed": "exited 137 false", "oom": "exited 0 true"}.get(outcome, "exited 143 false")
    docker = Mock(side_effect=["", "exited 0 false\n" + state])
    if outcome == "timeout":
        docker.side_effect = common.Stop("timeout")
    monkeypatch.setattr(primary, "run", docker)
    if outcome == "accepted":
        host.pause_replicas()
    else:
        with pytest.raises(common.Stop):
            host.pause_replicas()
    if outcome == "missing":
        docker.assert_not_called()
    else:
        assert docker.call_args_list[0] == call("docker", "stop", "--timeout=-1", "first", "second")
        assert docker.call_count == (1 if outcome == "timeout" else 2)


@pytest.mark.parametrize("failed", ["pause_replicas", "drain"])
def test_interrupted_pause_can_return_without_touching_the_pool(tmp_path, monkeypatch, failed):
    host = fake_primary(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    getattr(host, failed).side_effect = common.Stop("busy")
    with pytest.raises(common.Stop, match="busy"):
        host.export()
    assert host.journal.phase == "pausing"
    if failed == "pause_replicas":
        host.drain.assert_not_called()
    assert not (tmp_path / "to-c.dmz.tar").exists()
    monkeypatch.setenv("CHECK_ONLY", "1")
    with pytest.raises(common.Stop, match="началась"):
        host.export()
    monkeypatch.delenv("CHECK_ONLY")
    del host.resume_replicas
    host.ids.side_effect = [["pool"], ["db"], ["first", "second"]]
    docker = Mock()
    monkeypatch.setattr(primary, "run", docker)
    host.rollback()
    docker.assert_called_once_with("docker", "start", "first", "second")
    host.check_gateway.assert_called_once_with()
    host.stop_pool.assert_not_called()
    host.switch.assert_not_called()
    assert host.journal.phase == "local"


def test_retry_freezing_checks_for_new_connections(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("freezing")
    host.ids.side_effect = [[], ["pool"]]
    host.drain.side_effect = common.Stop("busy")
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    with pytest.raises(common.Stop, match="busy"):
        host.export()
    host.stop_pool.assert_not_called()
    assert host.journal.phase == "freezing"


@pytest.mark.parametrize("result, expected", [("busy", "120 с"), ("", "Не подтверждено"),
                                               (common.Stop("exec"), "Проверьте Docker")])
def test_drain_requires_positive_confirmation(tmp_path, monkeypatch, result, expected):
    host = fake_primary(tmp_path, monkeypatch)
    del host.drain
    host.ids.return_value = ["pool"]
    monkeypatch.setattr(common, "run", Mock(side_effect=[result]))
    with pytest.raises(common.Stop, match=expected):
        host.drain()


def test_return_after_starting_c_before_activation_also_requires_quiesce(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("exported")
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    with pytest.raises(common.Stop, match="quiesce"):
        host.rollback()
    assert host.journal.phase == "exported"
    host.quiesce()
    host.ids.return_value = ["restarted"]
    with pytest.raises(common.Stop, match="снова запущен"):
        host.rollback()
    assert host.journal.phase == "quiesced"
    host.switch.assert_not_called()


def test_export_resumes_only_after_source_is_removed(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    steps = Mock()
    for name in ("pause_replicas", "drain", "stop_pool", "resume_replicas"):
        steps.attach_mock(getattr(host, name), name)
    monkeypatch.setattr(primary, "export_pool", steps.export_pool)
    steps.export_pool.return_value = "digest"
    host.compose = steps.compose
    host.ids.side_effect = [["stale"], [], []]
    with pytest.raises(common.Stop, match="Остались"):
        host.export()
    assert host.journal.phase == "dumped"
    host.resume_replicas.assert_not_called()
    host.export()
    remove = call.compose("rm", "--stop", "--force", common.POOL, common.DB)
    assert steps.mock_calls == [call.pause_replicas(), call.drain(), call.stop_pool(),
                                call.export_pool(host, "to-c"), remove, remove, call.resume_replicas()]
    assert host.journal.phase == "exported"


@pytest.mark.parametrize("mode", ["local", "remote"])
def test_switch_checks_all_nginx_routes_before_final_health(tmp_path, monkeypatch, mode):
    host = fake_primary(tmp_path, monkeypatch)
    del host.switch, host.check_gateway
    host.path = tmp_path / "env"
    host.path.write_text("")
    host.ctx.remote = mode == "remote"
    host.ctx.start_timeout = 90
    host.up, host.reload = Mock(), Mock()
    wait = Mock(return_value=73)
    monkeypatch.setattr(primary.litellm_pool, "wait_for_pool", wait)
    host.switch(host.ctx.remote)
    wait.assert_called_once_with(host.ctx.containers, 2, 2, 90)
    host.ctx.health.assert_called_once_with(73)


def test_missing_gateway_peer_keeps_activation_incomplete(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("exported")
    del host.switch, host.check_gateway
    host.path = tmp_path / "env"
    host.path.write_text("")
    host.ctx.remote = True
    host.up, host.reload = Mock(), Mock()
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    monkeypatch.setattr(primary.litellm_pool, "wait_for_pool", Mock(side_effect=TimeoutError("coverage")))
    with pytest.raises(common.Stop, match="coverage"):
        host.activate()
    assert host.journal.phase == "activating"
    host.ctx.health.assert_not_called()
    host.test_route.assert_called_once_with("catalog")


def test_activation_requires_both_replicas_and_denies_changed_catalog(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("exported")
    host.test_route.side_effect = common.Stop("bad catalog")
    with pytest.raises(common.Stop):
        host.activate()
    host.switch.assert_not_called()
    host.ctx.counts = {"litellm": 2}
    host.ids.return_value = ["only-one"]
    with pytest.raises(common.Stop):
        host.replicas()


def test_real_remote_can_never_resume_the_stale_local_copy(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("remote", transfer="a" * 32)
    host.path = tmp_path / "env"
    host.path.write_text("CODEX_LB_MODE=remote\n")
    host.reload = Mock()
    host.up = Mock()
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    with pytest.raises(common.Stop, match="quiesce"):
        host.rollback()
    host.quiesce()
    assert host.journal.phase == "quiesced"
    host.pause_replicas.assert_called_once()
    with pytest.raises(common.Stop):
        host.rollback()
    host.up.assert_not_called()
    assert host.journal.phase == "returning"


def test_fresh_rollback_resumes_after_starting_base_replicas(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.journal.save("quiesced", fresh=True)
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    with pytest.raises(common.Stop, match="Нет подтверждения"):
        host.rollback()
    assert host.journal.phase == "quiesced"
    host.switch.assert_not_called()
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")

    def interrupted(remote):
        assert not remote and host.basic
        host.ids.return_value = ["base-1", "base-2"]
        raise KeyboardInterrupt

    host.switch.side_effect = interrupted
    with pytest.raises(KeyboardInterrupt):
        host.rollback()
    host.journal = common.Journal("A", "test-a", tmp_path)
    assert host.journal.phase == "resuming"
    host.switch = Mock()
    host.rollback()
    host.switch.assert_called_once_with(False)
    assert host.journal.phase == "admitted"


def test_return_volumes_do_not_reuse_original_pair(tmp_path, monkeypatch):
    env = tmp_path / "env"
    env.write_text("CODEX_LB_API_KEY=test\nCODEX_LB_POSTGRES_PASSWORD=test\nCODEX_LB_RESTORE_ID=" + "a"*32)
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "dmz-restore-test")
    model = primary.Context(stack="litellm-presidio-codex-lb", env_file=str(env)).model
    for volume in ("codex-lb-data", "codex-lb-pgdata"):
        assert model["volumes"][volume]["name"].startswith("dmz-restore-test_returned_" + "a"*32)


@pytest.mark.parametrize("complete", [False, True])
def test_synthetic_smoke_requires_a_completed_stream(complete):
    class Response(io.BytesIO):
        status = 200

    opener = Mock()
    delta = b'data: {"type":"response.output_text.delta","delta":"ready"}\n\n'
    done = b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
    opener.open.side_effect = [
        Response(b'{"id":"r1","output":[{}],"status":"completed"}'),
        Response(delta + (done if complete else b""))]
    if complete:
        primary.smoke_dialog(opener, "http://127.0.0.1:4000/v1/responses", "test")
    else:
        with pytest.raises(common.Stop):
            primary.smoke_dialog(opener, "http://127.0.0.1:4000/v1/responses", "test")
    one, two = [json.loads(call.args[0].data) for call in opener.open.call_args_list]
    assert one["prompt_cache_key"] == two["prompt_cache_key"] and two["previous_response_id"] == "r1"


def test_interrupted_restore_requires_the_same_package(tmp_path):
    stack = fake_pool(tmp_path)
    digest = transfer.export_pool(stack, "to-c")
    stack.journal.phase = "restoring"
    stack.journal.info.update(digest="0" * 64)
    with pytest.raises(common.Stop, match="тот же архив"):
        transfer.restore_pool(stack, "to-c", digest)
    stack.fresh_destination.assert_not_called()
    stack.journal.info.update(digest=digest)
    stack.sql.return_value = "1"
    with pytest.raises(common.Stop, match="не пуста"):
        transfer.restore_pool(stack, "to-c", digest)
    stack.fresh_destination.assert_called_once()


def test_admission_refuses_prior_pool_even_if_stopped(tmp_path, monkeypatch):
    host = fake_primary(tmp_path, monkeypatch)
    host.project = "test-a"
    monkeypatch.setattr(primary, "run", lambda *args: "old-data")
    with pytest.raises(common.Stop, match="тома"):
        host.admit()
    host.test_route.assert_not_called()
    assert host.journal.phase == "new"


def test_fresh_bootstrap_stays_disconnected_without_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "STATE", tmp_path)
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    host = server.Server.__new__(server.Server)
    host.journal = common.Journal("C", "test-c", tmp_path)
    host.journal.save("prepared")
    host.validate = host.compose = host.up = Mock()
    host.ids = Mock(return_value=[])
    host.gateway = Mock()
    host.inventory = Mock(side_effect=common.Stop("no key"))
    with pytest.raises(common.Stop, match="no key"):
        host.initialize()
    host.gateway.assert_called_once_with(probe=True)
    assert host.journal.phase == "initializing"
    host.inventory = Mock(return_value="2|1|t")
    host.initialize()
    assert host.journal.phase == "serving"
    host.gateway.assert_called_with()
    with pytest.raises(common.Stop):
        host.initialize()
    with pytest.raises(common.Stop):
        host.receive()
    with pytest.raises(common.Stop):
        host.rollback()


def test_stop_c_after_failed_start(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "STATE", tmp_path)
    monkeypatch.setattr("builtins.input", lambda _: "yes")
    host = server.Server.__new__(server.Server)
    host.journal = common.Journal("C", "test-c", tmp_path)
    host.journal.save("stopped")
    host.validate = Mock()
    host.compose = Mock()
    host.up = Mock(side_effect=[None, common.Stop("pool failed healthcheck")])
    host.gateway = Mock()

    with pytest.raises(common.Stop, match="healthcheck"):
        host.start()
    assert host.up.call_args_list == [call(common.DB), call(common.POOL)]
    host.gateway.assert_not_called()
    assert host.journal.phase == "stopped"

    host.stop()

    host.compose.assert_called_once_with("stop", "nginx", common.POOL, common.DB)
    assert host.journal.phase == "stopped"


def interrupt_after_save(host, operation, phase, directory):
    """Leave the real journal on disk, then reconstruct the local operator state."""
    save = host.journal.save

    def interrupted(name, **fields):
        save(name, **fields)
        if name == phase:
            raise KeyboardInterrupt

    host.journal.save = interrupted
    with pytest.raises(KeyboardInterrupt):
        operation()
    info = host.journal.info
    host.journal = common.Journal(info["host"], info["project"], directory)
    assert host.journal.phase == phase and host.journal.info == info
    operation()


@pytest.mark.parametrize("phase", ["pausing", "freezing", "dumped", "activating", "quiescing", "returning",
                                   "restoring", "restored", "resuming"])
def test_primary_resumes_after_journal_checkpoint(tmp_path, monkeypatch, phase):
    host = fake_primary(tmp_path, monkeypatch)
    host.path = tmp_path / "env"
    host.path.write_text("CODEX_LB_MODE=local\n")
    host.up, host.reload, host.compose = Mock(), Mock(), Mock()
    host.switch, host.fresh_destination = Mock(), Mock()
    host.sql.return_value = "0"
    transfer_id = "e" * 32
    digest = transfer.export_pool(fake_pool(tmp_path), "to-a")
    monkeypatch.setattr("builtins.input", lambda msg: digest if "SHA-256" in msg else "yes")
    dump = Mock(return_value=digest)
    monkeypatch.setattr(primary, "export_pool", dump)
    if phase in ("pausing", "freezing", "dumped"):
        interrupt_after_save(host, host.export, phase, tmp_path)
        assert host.journal.phase == "exported"
        host.pause_replicas.assert_called_once()
        host.drain.assert_called_once()
        host.stop_pool.assert_called_once()
        host.resume_replicas.assert_called_once()
        dump.assert_called_once()
        host.up.assert_not_called()
    elif phase == "activating":
        host.journal.save("exported", transfer=transfer_id)
        interrupt_after_save(host, host.activate, phase, tmp_path)
        assert host.journal.phase == "remote"
        host.switch.assert_called_once_with(True)
    elif phase == "quiescing":
        host.journal.save("remote", transfer=transfer_id)
        interrupt_after_save(host, host.quiesce, phase, tmp_path)
        host.pause_replicas.assert_called_once()
        assert host.journal.phase == "quiesced"
    else:
        host.journal.save("quiesced", transfer=transfer_id)
        interrupt_after_save(host, host.rollback, phase, tmp_path)
        assert host.journal.phase == "local"
        host.switch.assert_called_once_with(False)
        assert host.fresh_destination.call_count == int(phase == "restoring")
        host.up.assert_any_call(common.POOL, recreate=True)


@pytest.mark.parametrize("phase", ["preparing", "restoring", "restored", "starting", "returning", "initializing"])
def test_c_resumes_after_journal_checkpoint(tmp_path, monkeypatch, phase):
    monkeypatch.setattr(common, "STATE", tmp_path)
    monkeypatch.setattr(server, "STATE", tmp_path)
    host = server.Server.__new__(server.Server)
    host.journal = common.Journal("C", "test-c", tmp_path)
    host.folder = tmp_path
    host.validate, host.compose, host.gateway, host.up = Mock(), Mock(), Mock(), Mock()
    host.ids = Mock(return_value=[])
    host.sql = Mock(return_value="0")
    host.verify_inventory, host.inventory = Mock(), Mock()
    host.fresh_destination = Mock()
    digest = transfer.export_pool(fake_pool(tmp_path), "to-c")
    monkeypatch.setattr("builtins.input", lambda msg: digest if "SHA-256" in msg else "yes")
    if phase == "preparing":
        host.env = {"DMZ_DB_PASSWORD": "lab"}
        host.config = {"DMZ_API_BIND_IP": "127.0.0.1", "DMZ_ADMIN_BIND_IP": "127.0.0.1"}
        monkeypatch.setattr(server.socket, "socket", MagicMock())
        monkeypatch.setattr(server, "run", lambda _, cmd, *args: '{"cpus":1,"memory":1}' if cmd == "info" else "")
        monkeypatch.setattr(server, "check_postgres", Mock())
        interrupt_after_save(host, host.prepare, phase, tmp_path)
        assert host.journal.phase == "prepared"
        host.up.assert_called_once_with("probe", recreate=True)
    elif phase == "returning":
        host.journal.save("serving")
        dump = Mock(return_value=digest)
        monkeypatch.setattr(server, "export_pool", dump)
        interrupt_after_save(host, host.rollback, phase, tmp_path)
        assert host.journal.phase == "returned"
        dump.assert_called_once_with(host, "to-a")
        host.up.assert_called_once_with(common.DB)
    else:
        host.journal.save("prepared")
        operation = host.initialize if phase == "initializing" else host.receive
        interrupt_after_save(host, operation, phase, tmp_path)
        assert host.journal.phase == "serving"
        assert host.fresh_destination.call_count == int(phase == "restoring")
        host.up.assert_any_call(common.POOL)
        with pytest.raises(common.Stop):
            operation()
