"""A made-up network controller, so you can try the plugin with no real gear.
The standard library only. It wants the token in an Authorization header.

    python made_up_server.py [--host 0.0.0.0] [--port 8000] [--token made-up-token]
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


def _ap(number: int, switch_port: str) -> dict:
    return {
        "name": f"starter-ap{number}", "role": "ap", "up": True, "model": "EX-AP",
        "os": "exos 1.0", "ip": f"192.0.2.{10 + number}",
        "ports": [{"name": "port1", "up": True, "speed_mbps": 1000,
                   "mac": f"02:00:00:00:10:0{number}"}],
        "uplink": {"port": "port1", "neighbor": "starter-sw1", "neighbor_port": switch_port},
    }


DEVICES = [
    {"name": "starter-sw1", "role": "switch", "up": True, "model": "EX-SW8", "os": "exos 1.0",
     "ip": "192.0.2.10",
     "ports": [{"name": f"port{n}", "up": n < 3, "speed_mbps": 1000} for n in (1, 2, 3)]},
    _ap(1, "port1"),
    _ap(2, "port2"),
]
CLIENTS = [
    {"mac": "02:00:00:00:20:01", "ip": "198.51.100.21", "hostname": "starter-laptop",
     "ap": "starter-ap1", "ssid": "home", "vlan": 30},
    {"mac": "02:00:00:00:20:02", "ip": "198.51.100.22", "hostname": "starter-phone",
     "ap": "starter-ap2", "ssid": "home", "vlan": 30},
]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], token: str) -> None:
        super().__init__(address, Handler)
        self.token = token
        # copies, so that a test can change what the server reports
        self.lists = {"/api/devices": list(DEVICES), "/api/clients": list(CLIENTS)}


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            return self._answer(401, {"error": "that token is wrong"})
        found = self.server.lists.get(urlsplit(self.path).path)
        if found is None:
            return self._answer(404, {"error": "no such path"})
        self._answer(200, found)

    def _answer(self, status: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    p = argparse.ArgumentParser(description="A made-up network controller.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--token", default="made-up-token")
    a = p.parse_args()
    print(f"listening on {a.host}:{a.port}", flush=True)
    Server((a.host, a.port), a.token).serve_forever()


if __name__ == "__main__":
    main()
