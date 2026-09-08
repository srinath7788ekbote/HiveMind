"""Start/stop the HiveMind repo watcher.

Portable replacement for the old start_hivemind.bat / stop_hivemind.bat.
Invoked by ``make start`` / ``make stop``:

    python scripts/watcher_ctl.py start
    python scripts/watcher_ctl.py stop

``start`` validates the MCP server, runs an initial ingest for the active
client, then launches ``sync/watch_repos.py`` in the background and records
its pid in ``memory/watcher.pid``.  ``stop`` terminates that pid.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PID_FILE = ROOT / "memory" / "watcher.pid"
PY = sys.executable


def _read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text().strip())
    except Exception:
        return None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)  # signal 0 = existence check on POSIX and Windows
    except OSError:
        return False
    return True


def stop() -> int:
    pid = _read_pid()
    if pid is None:
        print("No watcher PID file found. Watcher may not be running.")
        return 0
    if _pid_alive(pid):
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"Watcher stopped (PID {pid}).")
        except OSError as exc:
            print(f"Could not stop PID {pid}: {exc}")
    else:
        print(f"Process {pid} not found; it may have already exited.")
    PID_FILE.unlink(missing_ok=True)
    return 0


def start() -> int:
    pid = _read_pid()
    if pid is not None and _pid_alive(pid):
        print(f"Watcher is already running (PID {pid}). Run 'make stop' first.")
        return 0
    if pid is not None:
        print("Stale PID file found; cleaning up.")
        PID_FILE.unlink(missing_ok=True)

    (ROOT / "memory").mkdir(exist_ok=True)

    print("[1/3] Testing MCP server...")
    result = subprocess.run(
        [PY, str(ROOT / "hivemind_mcp" / "hivemind_server.py"), "--test"]
    )
    if result.returncode != 0:
        print("ERROR: MCP server failed self-test. Check hivemind_mcp/hivemind_server.py")
        return 1

    client_file = ROOT / "memory" / "active_client.txt"
    client = client_file.read_text().strip() if client_file.exists() else ""
    if not client:
        print(
            "ERROR: No active client configured (memory/active_client.txt).\n"
            "  1. Copy clients/_example/ to clients/<your-client>/\n"
            "  2. Edit clients/<your-client>/repos.yaml\n"
            "  3. echo <your-client> > memory/active_client.txt\n"
            "  4. Re-run 'make start'"
        )
        return 1

    print(f"[2/3] Running initial ingest for client: {client}...")
    subprocess.run(
        [PY, str(ROOT / "ingest" / "crawl_repos.py"),
         "--client", client,
         "--config", str(ROOT / "clients" / client / "repos.yaml"),
         "--verbose"]
    )

    print("[3/3] Starting background watcher...")
    popen_kwargs: dict = {}
    if os.name == "nt":
        # Detach so the watcher outlives this launcher process.
        popen_kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen([PY, str(ROOT / "sync" / "watch_repos.py")], **popen_kwargs)

    time.sleep(2)
    # watch_repos.py writes its own pid file; fall back to the launched pid.
    if not PID_FILE.exists():
        PID_FILE.write_text(str(proc.pid))
    print(f"Watcher running (PID {_read_pid()}). Run 'make stop' to stop it.")
    return 0


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else ""
    if action == "start":
        return start()
    if action == "stop":
        return stop()
    print("usage: python scripts/watcher_ctl.py start|stop")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
