"""Plan, apply or revert a NOLIM cutover for the selected deployment."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

import deployment


ROOT = deployment.ROOT / "deploy/nolim"


def control(ctx, index, action="status"):
    out = ctx.compose("exec", "-T", "--index", str(index), "litellm", "/app/.venv/bin/python",
                      "-m", "litellm_guardrails.nolim_admin", action, capture=True)
    return json.loads(out.strip().splitlines()[-1])


def statuses(ctx):
    return [control(ctx, i + 1) for i in range(ctx.counts["litellm"])]


def approved(states):
    if not states or any(not s["ready"] or s["unavailable"] for s in states):
        raise deployment.DeploymentError("Wait for healthy catalogues and all replicas before switching")
    for field in ("origin", "claimed", "slots", "routes", "pending", "catalog_models",
                  "legacy_only", "advertised_methods"):
        if any(s[field] != states[0][field] for s in states):
            raise deployment.DeploymentError("NOLIM status differs across replicas")
    return {field: states[0][field] for field in ("origin", "claimed")}


@contextmanager
def installation_lock():
    directory = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise deployment.DeploymentError("Another NOLIM operation is running") from None
        yield
    finally:
        os.close(directory)


@contextmanager
def worker(ctx, index):
    process = subprocess.Popen(
        ctx.command + ["exec", "-T", "--index", str(index), "litellm", "/app/.venv/bin/python",
                       "-m", "litellm_guardrails.nolim_rotate"],
        env=ctx.environment, cwd=deployment.ROOT, text=True, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )

    def invoke(action, **payload):
        process.stdin.write(json.dumps(dict(action=action, **payload)) + "\n")
        process.stdin.flush()
        line = process.stdout.readline()
        if not line:
            raise deployment.DeploymentError("Lost contact with rotation worker")
        result = json.loads(line)
        if "error" in result:
            raise deployment.DeploymentError(result["error"])
        return result

    try:
        yield invoke
    finally:
        try:
            process.stdin.close()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
            process.wait()
        process.stdout.close()


def save_plan(path, state):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(state, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def read_plan(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, encoding="ascii") as stream:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077 or meta.st_uid != os.getuid():
            raise deployment.DeploymentError("Unsafe rotation plan file")
        return json.load(stream)


def rotate(ctx, path, apply, require_all):
    sys.path.insert(0, str(deployment.ROOT))
    from litellm_guardrails.nolim_import import read_keys

    if path.resolve().is_relative_to(deployment.ROOT.resolve()):
        raise deployment.DeploymentError("Keep rotation files outside the repository")
    keys = read_keys(path, "NOLIM")
    plan = path.with_name(path.name + ".plan")
    saved = read_plan(plan) if apply else None
    if not apply and plan.exists() and read_plan(plan).get("phase") in ("writing", "waiting"):
        raise deployment.DeploymentError("Resume the interrupted rotation with --apply")
    with ExitStack() as stack:
        replicas = [stack.enter_context(worker(ctx, i + 1)) for i in range(ctx.counts["litellm"])]

        def advance(action, state):
            result = replicas[0](action, state=state, keys=keys, require_all=require_all)
            save_plan(plan, result)
            return result

        state = advance("begin" if apply else "preview", saved)
        unchanged = len(keys) - len(state["changed"])
        pending = [n for n in state["changed"] if n not in state["done"]]
        print("Pending:", ", ".join(pending) or "none")
        print("Confirmed:", len(state["done"]), "unchanged:", unchanged, "total:", len(keys), flush=True)
        if not apply:
            return
        try:
            while state["phase"] != "complete":
                if state["phase"] == "writing":
                    state = advance("write", state)
                deadline = time.monotonic() + max(180, ctx.start_timeout)
                while not all(probe("probe", state=state)["visible"] for probe in replicas):
                    if time.monotonic() >= deadline:
                        raise deployment.DeploymentError("Replicas not ready; check status and resume")
                    time.sleep(2)
                state = advance("confirm", state)
                print("Confirmed:", len(state["done"]), "/", len(state["changed"]), flush=True)
        except BaseException:
            pending = len(state["batch"])
            remaining = len(state["changed"]) - len(state["done"]) - pending
            print("Stopped. Confirmed:", len(state["done"]), "unchanged:", unchanged,
                  "pending verification:", pending, "not started:", remaining,
                  "check:", ", ".join(state["batch"]), file=sys.stderr)
            raise


def run(action, path=None, apply=False, require_all=False):
    ctx = deployment.Context()
    ctx.require_primary()
    ctx.load_runtime()
    ctx.guard("preflight")
    ctx.guard("mutation")
    if "docker-compose.nolim.yml" not in ctx.files:
        raise deployment.DeploymentError("NOLIM is disabled")
    with installation_lock():
        if action == "rotate":
            if (ROOT / "drain").exists():
                raise deployment.DeploymentError("Finish the interrupted rollback before rotating")
            return rotate(ctx, path, apply, require_all)
        return switch(ctx, action)


def switch(ctx, action):
    path, drain = ROOT / "selection.json", ROOT / "drain"
    if action == "rollback":
        drain.touch(mode=0o600)
        print(control(ctx, 1, "drain"))
        deployment.update_env_value(ctx.env_file, "OPENAI_NOLIM_ENABLED", "false", preserve_permissions=True)
        deployment.Context().start(force=True, only_litellm=True)
        path.unlink(missing_ok=True)
        drain.unlink()
        return
    if drain.exists():
        raise deployment.DeploymentError("Finish the interrupted rollback before activating")
    current = statuses(ctx)
    print(json.dumps(current, indent=2))
    if action == "status":
        return
    state = approved(current)
    if not current[0]["pending"]:
        return
    with tempfile.NamedTemporaryFile("w", dir=ROOT, delete=False) as tmp:
        json.dump(state, tmp)
        # The read-only bind is consumed by the unprivileged LiteLLM UID.
        # The file contains public model names and an origin digest only.
        os.fchmod(tmp.fileno(), 0o644)
    os.replace(tmp.name, path)
    ctx.start(force=True, only_litellm=True)
    deadline = time.monotonic() + ctx.start_timeout
    while time.monotonic() < deadline:
        current = statuses(ctx)
        if all(s["ready"] and not s["pending"] for s in current) and approved(current) == state:
            print(json.dumps(current, indent=2))
            return
        time.sleep(3)
    raise deployment.DeploymentError("Keep ingress closed: check status or perform rollback")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("status", "activate", "rollback"):
        actions.add_parser(name)
    rotation = actions.add_parser("rotate")
    rotation.add_argument("--file", type=Path, dest="path", required=True)
    rotation.add_argument("--apply", action="store_true")
    rotation.add_argument("--require-all", action="store_true")
    try:
        run(**vars(parser.parse_args()))
    except (deployment.DeploymentError, OSError, ValueError, IndexError) as exc:
        sys.exit(f"NOLIM: {exc}")
