#!/usr/bin/env python3
"""Operator entry point. Run locally on A or C, never across SSH."""
import os
import sys

from dmz_common import ROOT, Stop, locked, require


def main():
    os.umask(0o077)
    action = os.environ.get("ACTION", "status")
    with locked():
        if (ROOT / ".env.dmz").exists():
            from dmz_server import Server
            require(not (ROOT / ".env.dmz-target").exists(), "Разделите рабочие каталоги A и C")
            host = Server()
            actions = {"prepare": host.prepare, "import": host.receive, "initialize": host.initialize,
                       "start": host.start,
                       "stop": host.stop, "metrics": host.metrics}
        else:
            from dmz_primary import Primary
            host = Primary()
            actions = {"export": host.export, "admit": host.admit, "activate": host.activate,
                       "health": host.health, "smoke": host.smoke, "quiesce": host.quiesce}
        actions.update(status=host.status, rollback=host.rollback)
        require(action in actions, "Проверьте локальный шаблон и ACTION: " + ", ".join(actions))
        require(os.environ.get("CHECK_ONLY", "0") in ("0", "1")
                and (action == "export" or os.environ.get("CHECK_ONLY", "0") == "0"),
                "CHECK_ONLY=1 поддерживается только для export")
        print("DMZ:", host.journal.info["host"], action, host.journal.phase, flush=True)
        actions[action]()


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        # Malformed inputs, TLS failures and DB errors can include private data.
        safe = str(exc) if isinstance(exc, Stop) else type(exc).__name__
        print("STOP:", safe, "Проверьте make dmz ACTION=status до продолжения.", file=sys.stderr)
        sys.exit(2)
