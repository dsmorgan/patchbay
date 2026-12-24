"""A fake UniFi controller on 127.0.0.1, self-hosted or UniFi OS, and an
invented network for it (#686).

Nobody has compared the UniFi OS side with a real console. Its paths, statuses,
and fields come from what other projects read: unpoller/unifi, aiounifi, and
unifly."""

from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER, PASSWORD = "viewer", "fake-unifi-password"
OK = {"rc": "ok"}


def port(idx, name=None, up=True, speed=1000, **more):
    return {"port_idx": idx, "name": name or f"Port {idx}", "up": up, "enable": True,
            "speed": speed if up else 0, "rx_bytes-r": 125000.0 if up else 0.0,
            "tx_bytes-r": 250000.0 if up else 0.0, "rx_errors": 0, "tx_errors": 0,
            "rx_dropped": 0, "tx_dropped": 0, **more}


SW1 = {"type": "usw", "mac": "02:00:00:00:02:01", "name": "sw1", "ip": "192.0.2.10",
       "model": "US8P60", "version": "7.1.26", "state": 1, "has_temperature": True,
       "general_temperature": 44, "port_table": [port(i, up=i in (1, 2, 3, 8)) for i in range(1, 9)],
       "uplink": {"type": "wire", "port_idx": 8, "uplink_mac": "02:00:00:00:01:01",
                  "uplink_device_name": "gw1", "uplink_remote_port": 8}}
SW2 = {"type": "usw", "mac": "02:00:00:00:02:02", "name": "sw2", "ip": "192.0.2.11",
       "model": "US8P150", "version": "7.1.26", "state": 1,
       "port_table": [port(i, "Attic" if i == 1 else None, up=i < 3) for i in range(1, 9)],
       "uplink": {"type": "wire", "port_idx": 1, "uplink_device_name": "sw1",
                  "uplink_remote_port": 3}}
SW_OFF = {**SW2, "mac": "02:00:00:00:02:03", "name": "sw3", "ip": "192.0.2.12", "state": 0,
          "uplink": {}}
AP1 = {"type": "uap", "mac": "02:00:00:00:03:01", "name": "ap1", "ip": "192.0.2.20",
       "model": "UAP6MP", "version": "6.7.1", "state": 1,
       "uplink": {"type": "wire", "name": "eth0", "up": True, "speed": 1000,
                  "rx_bytes-r": 5000.0, "tx_bytes-r": 9000.0, "uplink_device_name": "sw1",
                  "uplink_remote_port": 1}}
AP2 = {**AP1, "mac": "02:00:00:00:03:02", "name": "ap2", "ip": "192.0.2.21",
       "uplink": {**AP1["uplink"], "uplink_device_name": "gw1", "uplink_remote_port": 2}}
OUTSIDE = "203.0.113.7"
# a console with a gateway, a switch, and Wi-Fi in it
UDM = {"type": "udm", "mac": "02:00:00:00:01:01", "name": "gw1", "ip": OUTSIDE,
       "lan_ip": "192.0.2.1", "model": "UDM", "version": "4.0.21", "state": 1,
       "is_access_point": True,
       "port_table": [port(i, up=i in (2, 3, 4, 8)) for i in range(1, 9)]
       + [port(9, "WAN", ifname="eth8", is_uplink=True), port(10, "SFP+", up=False, ifname="eth9")],
       "uplink": {"type": "wire", "port_idx": 9, "ip": OUTSIDE, "name": "eth8", "up": True,
                  "speed": 1000},
       "wan1": {"port_idx": 9, "ip": OUTSIDE, "ifname": "eth8", "up": True},
       "wan2": {"port_idx": 10, "ifname": "eth9", "up": False},
       "x_inform_authkey": "fake-authkey"}
# a USG, with the fields of unpoller's examples/ugw.json and aiounifi's
# GATEWAY_USG3: ports by role, without numbers or rates, and a wan2 left from
# before the port was a LAN
USG_WAN = {"name": "wan", "ifname": "eth0", "ip": OUTSIDE, "mac": "02:00:00:00:01:02", "up": True,
           "enable": True, "speed": 1000, "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0,
           "tx_dropped": 0}
UGW = {"type": "ugw", "mac": "02:00:00:00:01:02", "name": "usg1", "ip": OUTSIDE,
       "model": "UGW3", "version": "4.4.57", "state": 1,
       "port_table": [
           USG_WAN,
           {**USG_WAN, "name": "lan", "ifname": "eth1", "ip": "192.0.2.1",
            "mac": "02:00:00:00:01:03"},
           {**USG_WAN, "name": "lan2", "ifname": "eth2", "ip": "0.0.0.0",
            "mac": "02:00:00:00:01:04", "up": False, "enable": False, "speed": 0}],
       "network_table": [{"purpose": "guest", "ip": "198.51.100.1", "vlan_enabled": True},
                         {"purpose": "corporate", "ip": "192.0.2.1", "vlan_enabled": False}],
       "ethernet_overrides": [{"ifname": "eth1", "networkgroup": "LAN"},
                              {"ifname": "eth0", "networkgroup": "WAN"}],
       "wan1": {**USG_WAN, "type": "wire", "rx_bytes-r": 1000, "tx_bytes-r": 2000},
       "wan2": {**USG_WAN, "type": "wire", "name": "wan2", "ifname": "eth1", "ip": "198.51.100.9",
                "rx_bytes-r": 512, "tx_bytes-r": 512},
       "uplink": {"name": "eth0", "ip": OUTSIDE, "type": "wire", "up": True, "speed": 1000,
                  "rx_bytes-r": 1000, "tx_bytes-r": 2000}}


def wired(n, sw_mac, sw_port, **more):
    return {"mac": f"02:00:00:00:04:{n:02x}", "ip": f"192.0.2.{100 + n}", "hostname": f"pc{n}",
            "is_wired": True, "sw_mac": sw_mac, "sw_port": sw_port, **more}


def wireless(n, ap_mac, **more):
    return {"mac": f"02:00:00:00:05:{n:02x}", "ip": f"192.0.2.{150 + n}", "hostname": f"phone{n}",
            "is_wired": False, "ap_mac": ap_mac, "essid": "example-wifi", **more}


CLIENTS = [wired(1, UDM["mac"], 3), wired(2, SW1["mac"], 2), wired(3, SW2["mac"], 2),
           # the provider's box, learned on the internet port
           wired(9, UDM["mac"], 9, ip="203.0.113.1", hostname="modem"),
           wireless(1, AP1["mac"], vlan=20), wireless(2, UDM["mac"])]
DEVICES = [UDM, SW1, SW2, AP1, AP2]


class Fake:
    """`answers` replaces what it says: {"METHOD /path": (status, headers, body)}."""

    def __init__(self, kind="os", devices=DEVICES, clients=CLIENTS, sites=("default",),
                 context=None):
        self.kind, self.devices, self.clients = kind, copy.deepcopy(devices), clients
        self.sites, self.answers = sites, {}
        self.seen: list[tuple[str, str]] = []
        self.passwords: list[str] = []          # the path of each request that had it
        self.tokens: list[str | None] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do(self):
                n = int(self.headers.get("Content-Length") or 0)
                sent = self.rfile.read(n)
                fake.seen.append((self.command, self.path))
                if PASSWORD.encode() in sent:
                    fake.passwords.append(self.path)
                status, headers, body = fake.answers.get(
                    f"{self.command} {self.path}") or fake.answer(
                    self.command, self.path, sent, self.headers)
                raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if context:
            self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.url = f"http{'s' if context else ''}://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def answer(self, method, path, sent, headers):
        console = self.kind == "os"
        no = (401, {}, {"error": {"code": 401, "message": "Unauthorized"}} if console else
              {"meta": {"rc": "error", "msg": "api.err.LoginRequired"}, "data": []})
        login = "/api/auth/login" if console else "/api/login"
        if path == "/":
            return (200, {"Content-Type": "text/html"}, "<title>UniFi OS</title>") if console \
                else (302, {"Location": "/manage"}, "")
        if method == "POST" and path == login:
            if json.loads(sent) != {"username": USER, "password": PASSWORD}:
                return no if console else (400, {}, {"meta": {"rc": "error",
                                                              "msg": "api.err.Invalid"}, "data": []})
            return (200, {"Set-Cookie": "TOKEN=good; Path=/; HttpOnly", "X-CSRF-Token": "csrf"},
                    {"unique_id": "1"} if console else {"meta": OK, "data": []})
        if path in ("/api/login", "/api/auth/login"):
            if console:
                return no
            return (400, {}, {"meta": {"rc": "error", "msg": "api.err.Invalid"}, "data": []}) \
                if path == "/api/login" else (404, {}, "")
        prefix = "/proxy/network/api" if console else "/api"
        if not path.startswith(prefix + "/"):
            return 404, {}, ""
        if "TOKEN=good" not in (headers.get("Cookie") or ""):
            return no
        self.tokens.append(headers.get("X-CSRF-Token"))
        path = path.removeprefix(prefix)
        if path == "/self/sites":
            return 200, {}, {"meta": OK, "data": [{"name": s, "desc": "A site"} for s in self.sites]}
        for what, rows in (("device", self.devices), ("sta", self.clients)):
            if path in [f"/s/{s}/stat/{what}" for s in self.sites]:
                return 200, {}, {"meta": OK, "data": rows}
        return 403, {}, {"meta": {"rc": "error", "msg": "api.err.NoPermission"}, "data": []}
