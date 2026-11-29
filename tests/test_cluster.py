import http.client
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from uuid import uuid4

from tailprint.backends import DemoBackend
from tailprint.network import Network
from tailprint.server import Server, Application
from tailprint.service import ensure_definition, withdraw, NAME, API
from tailprint.store import Store


class Publisher:
    active = False

    def start(self):
        self.active = True

    def stop(self):
        self.active = False


def network(node, ip):
    net = Network(
        {
            "Self": {"ID": node, "TailscaleIPs": [ip], "Tags": ["tag:tailprint"]},
            "CurrentTailnet": {"MagicDNSSuffix": "example.ts.net"},
        },
        8787,
    )
    net.service = Publisher()
    return net


def peer(net):
    return {
        "online": True,
        "ip": net.ips[0],
        "rank_ip": net.ips[0],
        "id": net.node_id,
        "host": net.name,
        "printers": ["Laser"],
        "cluster": net.announcement(),
    }


class ElectionTest(unittest.TestCase):
    @patch("tailprint.network.reachable_primary", return_value=None)
    def test_join_crash_and_rejoin(self, _):
        a = network("a", "100.64.0.100")
        b = network("b", "100.64.0.9")
        c = network("c", "100.64.0.20")
        nodes = [a, b, c]

        def tick(members):
            snapshot = {n.node_id: peer(n) for n in members}
            for n in members:
                n.trusted = set(snapshot) - {n.node_id}
                n.choose({k: v for k, v in snapshot.items() if k != n.node_id})

        for _ in range(3):
            tick([a])
        for _ in range(3):
            tick(nodes)
        self.assertEqual([n.leader for n in nodes], ["a"] * 3)
        a.advertised = False
        a.service.stop()
        for _ in range(4):
            tick([b, c])
        self.assertEqual([n.leader for n in [b, c]], ["b", "b"])
        for _ in range(3):
            tick(nodes)
        self.assertEqual([n.service.active for n in nodes], [False, True, False])

    @patch("tailprint.network.reachable_primary", return_value=None)
    def test_untrusted_claim_does_not_win(self, _):
        n = network("a", "100.64.0.100")
        other = network("intruder", "100.64.0.1")
        other.service.start()
        other.advertised = True
        for _ in range(2):
            n.choose({"intruder": peer(other)})
        self.assertTrue(n.advertised)


class ServiceTest(unittest.TestCase):
    @patch.dict(os.environ, {"TAILPRINT_TS_API_TOKEN": "test"})
    @patch("tailprint.service.urlopen")
    def test_create_only_if_missing(self, open_url):
        open_url.side_effect = [
            HTTPError(API, 404, "missing", {}, None),
            io.BytesIO(b"{}"),
        ]
        ensure_definition()
        req = open_url.call_args.args[0]
        self.assertEqual(req.get_method(), "PUT")
        self.assertEqual(json.loads(req.data)["ports"], ["tcp:443"])
        open_url.reset_mock(side_effect=True)
        open_url.return_value = io.BytesIO(
            b'{"ports":["tcp:443"],"tags":["tag:existing"]}'
        )
        ensure_definition()
        self.assertEqual(open_url.call_count, 1)
        self.assertEqual(open_url.call_args.args[0].get_method(), "GET")

    @patch("tailprint.service.command")
    @patch("tailprint.service.executable", return_value="tailscale")
    def test_withdraw_only_owned_route(self, _, cmd):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "service-target"
            target = "http://127.0.0.1:19345"
            for registered, owned in [(target, True), ("http://127.0.0.1:99", False)]:
                marker.write_text(target)
                cmd.reset_mock()
                cmd.return_value = json.dumps(
                    {
                        "Services": {
                            NAME: {
                                "TCP": {"443": {"HTTPS": True}},
                                "Web": {
                                    "tailprint.example.ts.net:443": {
                                        "Handlers": {"/": {"Proxy": registered}}
                                    }
                                },
                            }
                        }
                    }
                )
                withdraw(marker)
                self.assertEqual(cmd.call_count, 2 if owned else 1)
                if owned:
                    self.assertEqual(cmd.call_args.args[0][-2:], ["clear", NAME])


class RelayTest(unittest.TestCase):
    def serve(self, net, gateway=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        app = Application(Store(path), DemoBackend(), net, path)
        server = Server("127.0.0.1", 0, app, gateway=gateway)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    def req(self, server, method, path, body=None, extra=None):
        host = "tailprint.example.ts.net"
        headers = {
            "Host": host,
            "Origin": "https://" + host,
            "X-Forwarded-Host": host,
            "X-Forwarded-For": "100.64.0.11",
            "X-Forwarded-Proto": "https",
            "X-Tailprint": "1",
            "Content-Type": "application/octet-stream",
        }
        headers.update(extra or {})
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            conn.request(method, path, body, headers)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())
        finally:
            conn.close()

    def test_forward_retry_after_failover(self):
        worker = network("worker", "100.64.0.55")
        host = self.serve(worker)
        host.app.store.publish("Laser", True)
        task = urlencode(
            {
                "name": "page.pdf",
                "printer": "Laser",
                "id": str(uuid4()),
                "copies": 1,
                "owner": "worker",
            }
        )
        for candidate in ("one", "two"):
            coordinator = network(candidate, "100.64.0.10")
            coordinator.known["100.64.0.11"] = "client"
            coordinator.port = host.server_port
            coordinator.peers["worker"] = {**peer(worker), "ip": "127.0.0.1"}
            coordinator.service.start()
            coordinator.advertised = True
            gateway = self.serve(coordinator, True)
            worker.known["127.0.0.1"] = worker.leader = candidate
            worker.trusted = {candidate}
            self.assertEqual(
                self.req(gateway, "GET", "/api/network")[1]["peers"][0]["id"], "worker"
            )
            self.assertEqual(
                self.req(gateway, "POST", "/api/jobs?" + task, b"%PDF-1.7\n%%EOF")[0],
                202,
            )
            self.assertEqual(len(self.req(gateway, "GET", "/api/jobs")[1]), 1)
            self.assertEqual(self.req(gateway, "GET", "/api/local")[0], 404)
            self.assertEqual(
                self.req(
                    gateway,
                    "POST",
                    "/api/jobs?" + task,
                    b"x",
                    {"Origin": "http://elsewhere"},
                )[0],
                403,
            )
            self.assertEqual(self.req(gateway, "GET", "/api/relay/jobs")[0], 403)
            self.assertEqual(self.req(host, "GET", "/api/relay/jobs")[0], 403)
            worker.leader = None
            self.assertEqual(
                self.req(gateway, "POST", "/api/jobs?" + task, b"%PDF-1.7\n%%EOF")[0],
                403,
            )
            coordinator.advertised = False
            self.assertEqual(self.req(gateway, "GET", "/api/network")[0], 503)
        self.assertEqual(len(host.app.store.history("client")), 1)


class BackgroundTest(unittest.TestCase):
    def test_detached_agent_starts_and_stops(self):
        import socket
        import subprocess
        import sys
        import time

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        cli = [sys.executable, "-m", "tailprint", "--port", port]
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(
                cli + ["--demo", "--background", "--data-dir", folder],
                check=True,
                capture_output=True,
                timeout=55,
            )
            try:
                conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=3)
                try:
                    conn.request("GET", "/api/network")
                    self.assertTrue(json.loads(conn.getresponse().read())["demo"])
                finally:
                    conn.close()
            finally:
                subprocess.run(
                    cli + ["--stop"], check=True, capture_output=True, timeout=8
                )
            for _ in range(100):
                with socket.socket() as sock:
                    if sock.connect_ex(("127.0.0.1", int(port))) != 0:
                        try:
                            (Path(folder) / "agent.log").unlink()
                            break
                        except PermissionError:
                            pass
                time.sleep(0.1)
            else:
                self.fail("Detached agent did not stop")
