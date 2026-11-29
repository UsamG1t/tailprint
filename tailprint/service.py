"""Lifecycle of the dedicated Tailscale Service and its local Serve endpoint."""

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from .backends import PrintError, command
from .network import executable

NAME = "svc:tailprint"
API = "https://api.tailscale.com/api/v2/tailnet/-/services/svc:tailprint"


def ensure_definition():
    token = os.getenv("TAILPRINT_TS_API_TOKEN")
    if not token:
        return  # An administrator may have provisioned the service already.
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    try:
        with urlopen(Request(API, headers=headers), timeout=8) as resp:
            definition = json.load(resp)
    except HTTPError as exc:
        if exc.code != 404:
            raise PrintError(f"Tailscale Services API: HTTP {exc.code}") from exc
        body = json.dumps(
            {"name": NAME, "ports": ["tcp:443"], "comment": "TailPrint"}
        ).encode()
        with urlopen(Request(API, data=body, method="PUT", headers=headers), timeout=8):
            return
    if not {"tcp:443", "do-not-validate"}.intersection(definition.get("ports") or []):
        raise PrintError("В определении svc:tailprint требуется порт tcp:443.")


def configured():
    cfg = json.loads(command([executable(), "serve", "status", "--json"])) or {}
    return (cfg.get("Services") or {}).get(NAME) or {}


def owns(config, target):
    web = list((config.get("Web") or {}).values())
    return (
        len(web) == 1
        and web[0].get("Handlers") == {"/": {"Proxy": target}}
        and set(config.get("TCP") or {}) == {"443"}
    )


def withdraw(marker):
    if not marker.exists():
        return
    target = marker.read_text(encoding="ascii")
    current = configured()
    if owns(current, target):
        command([executable(), "serve", "clear", NAME])
    elif not current:
        # Serve may have updated advertised services before endpoint configuration failed.
        command([executable(), "serve", "drain", NAME])
    marker.unlink(missing_ok=True)


def host(directory, port):
    # Serve persists its configuration. A separate pipe owner also releases it if
    # the application is killed without running Python's finally blocks.
    from .__main__ import instance_lock

    marker = directory / "service-target"
    with instance_lock(directory, "service.lock"):
        withdraw(marker)
        if configured():
            raise PrintError(
                "На этом узле svc:tailprint уже имеет стороннюю конфигурацию Serve."
            )
        target = f"http://127.0.0.1:{port}"
        marker.write_text(target, encoding="ascii")
        try:
            command(
                [executable(), "serve", "--service=" + NAME, "--https=443", target],
                timeout=25,
            )
            print("ready", flush=True)
            sys.stdin.buffer.read()
        finally:
            withdraw(marker)


class Advertisement:
    def __init__(self, directory, port):
        self.directory = directory
        self.port = port
        self.child = None
        self.provisioned = False
        self.next_check = 0

    def provision(self):
        if self.provisioned or time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + 60
        ensure_definition()
        self.provisioned = True

    def start(self):
        self.stop()
        child = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tailprint.service",
                str(self.directory),
                str(self.port),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
            env={
                **{
                    k: v for k, v in os.environ.items() if k != "TAILPRINT_TS_API_TOKEN"
                },
                "PYTHONIOENCODING": "utf-8",
            },
        )
        self.child = child
        answer = child.stdout.readline().strip()
        if answer != "ready":
            self.stop()
            raise PrintError(answer or "Не удалось запустить анонс Tailscale Serve.")

    @property
    def active(self):
        child = self.child
        return child is not None and child.poll() is None

    def stop(self):
        if self.child is not None:
            self.child.stdin.close()
            self.child.wait()
            self.child.stdout.close()
            self.child = None


if __name__ == "__main__":
    try:
        host(Path(sys.argv[1]), int(sys.argv[2]))
    except (
        OSError,
        PrintError,
        ValueError,
        subprocess.TimeoutExpired,
        SystemExit,
    ) as exc:
        print(str(exc)[:350], flush=True)
        logging.error("Tailscale Serve: %s", exc)
        sys.exit(1)
