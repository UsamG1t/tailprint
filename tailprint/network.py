"""Discover only the Tailprint catalog on peers reported by the local Tailscale client."""

import http.client
import ipaddress
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .backends import PrintError, command


def executable():
    candidates = [
        shutil.which("tailscale"),
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ]
    if os.environ.get("ProgramFiles"):
        candidates.append(
            Path(os.environ["ProgramFiles"]) / "Tailscale" / "tailscale.exe"
        )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(candidate)
    raise PrintError("Установите Tailscale и подключите этот компьютер к своей сети.")


def tail_ips(node):
    v4 = ipaddress.ip_network("100.64.0.0/10")
    v6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
    ips = [ipaddress.ip_address(s) for s in (node.get("TailscaleIPs") or [])]
    return [
        str(ip) for ip in sorted(ips, key=lambda x: x.version) if ip in v4 or ip in v6
    ]


def hostport(ip, port):
    return f"[{ip}]:{port}" if ":" in ip else f"{ip}:{port}"


def read_status():
    status = json.loads(command([executable(), "status", "--json"]))
    if status.get("BackendState") != "Running" or not tail_ips(status["Self"]):
        raise PrintError("Tailscale не подключён. Проверьте tailscale status.")
    return status


def read_catalog(ip, port):
    conn = http.client.HTTPConnection(ip, port, timeout=2)
    try:
        conn.request("GET", "/api/v1/catalog")
        response = conn.getresponse()
        if response.status != 200:
            return None
        data = json.loads(response.read(65537))
        if not isinstance(data, dict) or data.get("service") != "tailprint/1":
            return None
        queues = data.get("printers")
        if not isinstance(queues, list) or len(queues) > 512:
            return None
        if any(not isinstance(p, str) or not 0 < len(p) <= 256 for p in queues):
            return None
        cluster = data.get("cluster")
        data["cluster"] = cluster if isinstance(cluster, dict) else {}
        return data
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def peer_catalog(ip, port):
    catalog = read_catalog(ip, port)
    return catalog["printers"] if catalog else None


def reachable_primary(host):
    conn = http.client.HTTPSConnection(host, timeout=3)
    try:
        conn.request("GET", "/api/v1/catalog")
        resp = conn.getresponse()
        if resp.status == 200:
            data = json.loads(resp.read(65537))
            claim = data["cluster"]
            if (
                data["service"] == "tailprint/1"
                and claim["name"] == "svc:tailprint"
                and claim["primary"] is True
            ):
                return claim["node"]
    except (OSError, http.client.HTTPException, KeyError, TypeError, ValueError):
        pass
    finally:
        conn.close()
    return None


def elect(candidates):
    """Retain a live incumbent. Resolve concurrent announcements and vacancies numerically."""
    leaders = [c for c in candidates if c[2]]

    def rank(entry):
        addr = ipaddress.ip_address(entry[1])
        return addr.version, int(addr), entry[0]

    return min(leaders or candidates, key=rank)[0] if candidates else None


class Network:
    def __init__(self, status, port, demo=False, candidate_tag="tag:tailprint"):
        self.candidate_tag = candidate_tag
        self.port = port
        self.demo = demo
        self.bound = []
        self.service = None
        self.leader = None
        self.advertised = False
        self.retry_after = 0
        self.nominee = None
        self.rounds = 0
        self.lock = threading.Lock()
        self.peers = {}
        self.error = ""
        self.known = {}
        self.update_nodes(status)

    def update_nodes(self, status):
        own = status["Self"]
        self.name = own.get("HostName") or socket.gethostname()
        self.ips = tail_ips(own)
        self.node_id = own.get("ID") or (self.ips[0] if self.ips else "local")
        self.eligible = self.candidate_tag in (own.get("Tags") or [])
        self.suffix = (
            (
                (status.get("CurrentTailnet") or {}).get("MagicDNSSuffix")
                or status.get("MagicDNSSuffix")
                or ""
            )
            .lower()
            .rstrip(".")
        )
        self.service_host = "tailprint." + self.suffix if self.suffix else ""
        self.dns = set(
            filter(
                None, (self.name.lower(), own.get("DNSName", "").lower().rstrip("."))
            )
        )
        nodes = []
        known = {}
        trusted = set()
        for node in (status.get("Peer") or {}).values():
            ips = tail_ips(node)
            if not ips:
                continue
            stable_id = node.get("ID") or ips[0]
            if self.candidate_tag in (node.get("Tags") or []):
                trusted.add(stable_id)
            for ip in ips:
                known[ip] = stable_id
            nodes.append(
                (
                    stable_id,
                    node.get("HostName") or ips[0],
                    ips,
                    bool(node.get("Online")),
                )
            )
        with self.lock:
            self.known = known
            self.trusted = trusted
        return nodes

    def refresh(self):
        status = read_status()
        nodes = self.update_nodes(status)

        def inspect(node):
            key, name, ips, online = node
            catalog = None
            queues = None
            ip = ips[0]
            if online:
                for ip in ips:
                    catalog = read_catalog(ip, self.port)
                    queues = catalog["printers"] if catalog else None
                    if queues is not None:
                        break
            if queues is None and key not in self.peers:
                return key, None
            old = self.peers.get(key, {})
            return key, {
                "id": key,
                "ip": ip,
                "rank_ip": ips[0],
                "cluster": catalog["cluster"]
                if catalog and "cluster" in catalog
                else old.get("cluster", {}),
                "host": name,
                "url": "http://" + hostport(ip, self.port),
                "online": queues is not None,
                "printers": old.get("printers", []) if queues is None else queues,
            }

        with ThreadPoolExecutor(max_workers=12) as pool:
            found = {k: v for k, v in pool.map(inspect, nodes) if v}
        with self.lock:
            self.peers = found
            self.error = ""
        if self.service:
            self.choose(found)

    def announcement(self):
        return {
            "name": "svc:tailprint",
            "node": self.node_id,
            "candidate": bool(
                self.service
                and self.eligible
                and self.service_host
                and time.monotonic() >= self.retry_after
            ),
            "primary": self.advertised
            and self.service is not None
            and self.service.active,
        }

    def choose(self, peers):
        own = self.announcement()
        candidates = (
            [(self.node_id, self.ips[0], own["primary"])] if own["candidate"] else []
        )
        for key, peer in peers.items():
            claim = peer["cluster"]
            if (
                key in self.trusted
                and peer["online"]
                and isinstance(claim, dict)
                and claim.get("name") == "svc:tailprint"
                and claim.get("candidate") is True
            ):
                candidates.append((key, peer["rank_ip"], claim.get("primary") is True))
        winner = elect(candidates)
        if winner != self.nominee:
            self.nominee, self.rounds = winner, 0
        self.rounds += 1
        if winner != self.node_id:
            self.advertised = False
            self.leader = (
                winner
                if any(key == winner and primary for key, _, primary in candidates)
                else None
            )
            self.service.stop()
            if winner is None:
                self.error = f"Нет доступного кандидата с тегом {self.candidate_tag}."
            return
        if own["primary"]:
            return
        self.leader = None
        if self.rounds < 2:
            return
        incumbent = reachable_primary(self.service_host)
        if isinstance(incumbent, str) and incumbent in self.trusted:
            self.leader = incumbent
            return
        try:
            self.service.start()
        except (OSError, PrintError, subprocess.SubprocessError) as exc:
            self.advertised = False
            self.retry_after = time.monotonic() + 45
            self.error = str(exc)
            logging.warning("Анонс svc:tailprint: %s", exc)
            return
        self.leader = self.node_id
        self.advertised = True

    def run(self, stop):
        while not stop.is_set():
            try:
                provision_error = ""
                if self.service:
                    try:
                        self.service.provision()
                    except (OSError, ValueError, PrintError) as exc:
                        provision_error = f"Tailscale Services API: {exc}"
                        logging.warning("%s", provision_error)
                self.refresh()
                if provision_error:
                    self.error = provision_error
            except (
                PrintError,
                OSError,
                ValueError,
                KeyError,
                subprocess.TimeoutExpired,
            ) as exc:
                if self.service:
                    self.advertised = False
                    self.leader = self.nominee = None
                    self.service.stop()
                logging.warning("Tailscale: %s", exc)
                with self.lock:
                    self.known = {}
                    self.error = "Нет связи с Tailscale. Проверьте подключение агента."
                    self.peers = {
                        k: {**p, "online": False} for k, p in self.peers.items()
                    }
            stop.wait(5 if self.service else 20)
