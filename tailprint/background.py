"""Launch the normal CLI detached and report readiness to its caller."""

import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def launch(directory, port):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    logfile = directory / "agent.log"
    flags = (
        {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
        }
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with tempfile.TemporaryDirectory(dir=directory) as d, logfile.open("ab") as log:
        ready = Path(d).resolve() / "ready"
        args = [a for a in sys.argv[1:] if a != "--background"]
        child = subprocess.Popen(
            [sys.executable, "-m", "tailprint", *args],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            env={**os.environ, "TAILPRINT_READY_FILE": str(ready)},
            **flags,
        )
        for _ in range(450):
            if child.poll() is not None:
                raise SystemExit(f"Агент завершился при запуске. Журнал: {logfile}")
            if ready.exists():
                print(
                    f"TailPrint PID {child.pid} · http://127.0.0.1:{port} · {logfile}"
                )
                return
            time.sleep(0.1)
        child.terminate()
        raise SystemExit(f"Истекло время запуска. Журнал: {logfile}")


def stop(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(
            "POST",
            "/api/stop",
            b"",
            {"Origin": f"http://127.0.0.1:{port}", "X-Tailprint": "1"},
        )
        resp = conn.getresponse()
        if resp.status != 200 or json.loads(resp.read(1024)) != {"ok": True}:
            raise SystemExit("Агент не подтвердил остановку.")
        print("TailPrint завершает работу.")
    finally:
        conn.close()
