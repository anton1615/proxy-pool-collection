import contextlib
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
from gateway import profile  # noqa: E402

PREFIX = "abcdef12-3456-789a-bcde-f01234567890"
VLESS_UUID = "66666666-7777-8888-9999-000000000000"
HOST = "gateway.test"
POOL_HOST = "198.51.100.7"


def instance(uid, port, host=POOL_HOST):
    """One foxy or urn entry, as the pool's _instance_json writes it."""
    return {"uid": uid, "port": port, "proxy": "socks5://%s:%s" % (host, port),
            "country": "jp", "upstream": "exit", "accounts": 5, "created_at": 1.5,
            "rotated_at": 2.5, "backend_alive": True}


def windscribe(uid, port, host=POOL_HOST):
    """One windscribe entry, as node_json writes it."""
    return {"uid": uid, "public_port": port,
            "socks": "socks5://%s:%s" % (host, port),
            "country": "jp", "node": "Tokyo", "node_ip": "203.0.113.1",
            "cred": "cred", "batch": [], "quota": None, "created_at": 1.5,
            "up": True, "active": 0}


def client(port):
    """One shared-mihomo client, as its /status writes it."""
    return {"port": port, "node": "vpngate-host", "added": 1.5}


def foxy_status(instances):
    return {"instances": instances,
            "accounts": {"total": 5, "free": 0, "assigned": 5, "dead": 0,
                         "quarantined": 0, "quota_left_bytes": 0}}


def urn_status(instances):
    return {"host": POOL_HOST, "instances": instances,
            "accounts": {"total": 5, "free": 0, "assigned": 5, "dead": 0,
                         "quota_left_bytes": 0}}


def ws_status(nodes):
    return {"nodes": nodes, "accounts": [], "free_nodes": 0, "serverlist_age": 1.5}


def vg_status(clients):
    return {"count": len(clients), "clients": clients}


def found(pool, uid, ptype, host, port):
    return {"pool": pool, "uid": uid, "type": ptype, "host": host, "port": port}


class Shell(BaseHTTPRequestHandler):
    """Stands in for the reverse-proxy shell: answers a path with its body."""
    protocol_version = "HTTP/1.1"
    bodies = {}
    requests = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Shell.requests.append(self.path)
        body = Shell.bodies.get(self.path)
        if body is None:
            self.send_error(404)
            return
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ProfileTest(unittest.TestCase):
    def setUp(self):
        Shell.bodies, Shell.requests = {}, []
        self.shell = ThreadingHTTPServer(("127.0.0.1", 0), Shell)
        threading.Thread(target=self.shell.serve_forever, daemon=True).start()
        self.addCleanup(self.shell.server_close)
        self.addCleanup(self.shell.shutdown)
        self.cfg = {"prefix": PREFIX, "vless_uuid": VLESS_UUID, "public_host": HOST,
                    "public_port": 443,
                    "shell_url": "http://127.0.0.1:%d" % self.shell.server_address[1]}

    def serve(self, **bodies):
        Shell.bodies = bodies

    def logged(self, call):
        """Run call with stderr captured: (result, log lines)."""
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            return call(), log.getvalue().splitlines()

    def build(self):
        """Build the profile with stderr captured: (parsed profile, log lines)."""
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            built = json.loads(profile.build_profile_from(
                {pool: profile.instances(pool, self.cfg) for pool in profile.POOLS}, self.cfg))
        return built, log.getvalue().splitlines()

    def test_foxy_and_urn_adapters_read_instances(self):
        self.serve(**{
            "/p/foxy/status": foxy_status([instance("rot5m-foxy", 20014),
                                           instance("cli-a", 20160)]),
            "/p/urn/status": urn_status([instance("cli-b", 21174)]),
        })
        self.assertEqual(profile.instances("foxy", self.cfg), [
            found("foxy", "rot5m-foxy", "socks5", POOL_HOST, 20014),
            found("foxy", "cli-a", "socks5", POOL_HOST, 20160)])
        self.assertEqual(profile.instances("urn", self.cfg), [
            found("urn", "cli-b", "socks5", POOL_HOST, 21174)])
        self.assertEqual(Shell.requests, ["/p/foxy/status", "/p/urn/status"])

    def test_ws_adapter_reads_nodes(self):
        self.serve(**{
            "/p/ws/status": ws_status([windscribe("cli-c", 23001),
                                       windscribe("cli-d", 23002)]),
        })
        self.assertEqual(profile.instances("ws", self.cfg), [
            found("ws", "cli-c", "socks5", POOL_HOST, 23001),
            found("ws", "cli-d", "socks5", POOL_HOST, 23002)])
        self.assertEqual(Shell.requests, ["/p/ws/status"])

    def test_vg_adapter_reads_clients(self):
        self.serve(**{
            "/p/vg/api/status": vg_status({"cli-e": client(7911), "cli-f": client(7912)}),
        })
        self.assertEqual(profile.instances("vg", self.cfg), [
            found("vg", "cli-e", "http", "127.0.0.1", 7911),
            found("vg", "cli-f", "http", "127.0.0.1", 7912)])
        self.assertEqual(Shell.requests, ["/p/vg/api/status"])

    def test_pool_without_adapter_yields_nothing_and_one_log_line(self):
        instances, log = self.logged(lambda: profile.instances("ray", self.cfg))
        self.assertEqual(instances, [])
        self.assertEqual(len(log), 1)
        self.assertIn("ray", log[0])
        self.assertNotIn(PREFIX, log[0])
        self.assertEqual(Shell.requests, [])

    def test_wildcard_host_becomes_loopback_and_null_port_is_skipped(self):
        self.serve(**{
            "/p/foxy/status": foxy_status([instance("cli-a", 20014, "0.0.0.0"),
                                           instance("cli-b", 20015, ""),
                                           instance("cli-c", None)]),
        })
        instances, log = self.logged(lambda: profile.instances("foxy", self.cfg))
        self.assertEqual(instances, [
            found("foxy", "cli-a", "socks5", "127.0.0.1", 20014),
            found("foxy", "cli-b", "socks5", "127.0.0.1", 20015)])
        self.assertEqual(len(log), 1)
        self.assertIn("cli-c", log[0])
        self.assertNotIn(PREFIX, log[0])

    def test_empty_inventory_yields_no_nodes_and_no_group(self):
        self.serve(**{
            "/p/foxy/status": foxy_status([]),
            "/p/urn/status": urn_status([instance("cli-b", 21174)]),
            "/p/ws/status": ws_status([]),
            "/p/vg/api/status": vg_status({}),
        })
        built, log = self.build()
        self.assertEqual([node["name"] for node in built["proxies"]], ["urn-cli-b"])
        self.assertEqual([group["name"] for group in built["proxy-groups"]],
                         ["urn", "PROXY"])
        self.assertEqual(built["proxy-groups"][-1]["proxies"], ["urn"])
        self.assertEqual(log, [])

    def test_uids_that_are_not_plain_names_are_skipped_and_logged(self):
        skipped = ("cli/b", "cli b", "..", ".")
        entries = [instance(uid, 20014) for uid in ("cli-a",) + skipped]
        self.serve(**{"/p/foxy/status": foxy_status(entries)})
        instances, log = self.logged(lambda: profile.instances("foxy", self.cfg))
        self.assertEqual(instances, [found("foxy", "cli-a", "socks5", POOL_HOST, 20014)])
        self.assertEqual(len(log), len(skipped))
        for uid in skipped:
            self.assertTrue(any(repr(uid) in line for line in log), uid)
        self.assertNotIn(PREFIX, "\n".join(log))

    def test_same_uid_in_two_pools_has_two_node_names(self):
        self.serve(**{
            "/p/foxy/status": foxy_status([instance("shared", 20014)]),
            "/p/urn/status": urn_status([instance("shared", 21174)]),
            "/p/ws/status": ws_status([]),
            "/p/vg/api/status": vg_status({}),
        })
        built, _ = self.build()
        self.assertEqual([node["name"] for node in built["proxies"]],
                         ["foxyvpn-shared", "urn-shared"])
        self.assertEqual([node["ws-opts"]["path"] for node in built["proxies"]],
                         ["/%s/vless/foxy/shared" % PREFIX,
                          "/%s/vless/urn/shared" % PREFIX])

    def test_profile_parses_and_equals_expected_json(self):
        self.serve(**{
            "/p/foxy/status": foxy_status([instance("rot5m-foxy", 20014, "127.0.0.1"),
                                           instance("cli-a", 20160, "127.0.0.1")]),
            "/p/urn/status": urn_status([instance("cli-b", 21174, "127.0.0.1")]),
            "/p/ws/status": ws_status([windscribe("cli-c", 23001, "127.0.0.1")]),
            "/p/vg/api/status": vg_status({"cli-e": client(7911)}),
        })

        def node(name, pool, uid):
            return {"name": name, "type": "vless", "server": HOST, "port": 443,
                    "uuid": VLESS_UUID, "udp": False, "tls": True, "network": "ws",
                    "ws-opts": {"path": "/%s/vless/%s/%s" % (PREFIX, pool, uid)}}

        expected = {
            "proxies": [node("foxyvpn-rot5m-foxy", "foxy", "rot5m-foxy"),
                        node("foxyvpn-cli-a", "foxy", "cli-a"),
                        node("urn-cli-b", "urn", "cli-b"),
                        node("ws-cli-c", "ws", "cli-c"),
                        node("vg-cli-e", "vg", "cli-e")],
            "proxy-groups": [
                {"name": "foxyvpn", "type": "select",
                 "proxies": ["foxyvpn-rot5m-foxy", "foxyvpn-cli-a"]},
                {"name": "urn", "type": "select", "proxies": ["urn-cli-b"]},
                {"name": "WS", "type": "select", "proxies": ["ws-cli-c"]},
                {"name": "vg", "type": "select", "proxies": ["vg-cli-e"]},
                {"name": "PROXY", "type": "select",
                 "proxies": ["foxyvpn", "urn", "WS", "vg"]},
            ],
            "rules": ["MATCH,PROXY"],
        }
        built, log = self.build()
        self.assertEqual(built, expected)
        self.assertEqual(log, [])
        for node_ in built["proxies"]:
            self.assertTrue(node_["ws-opts"]["path"].startswith("/%s/vless/" % PREFIX))
        self.assertEqual(profile.node_path("vg", "cli-e", self.cfg),
                         "/%s/vless/vg/cli-e" % PREFIX)
        self.assertEqual(profile.node_name("ws", "cli-c"), "ws-cli-c")
        self.assertEqual(Shell.requests, ["/p/foxy/status", "/p/urn/status",
                                          "/p/ws/status", "/p/vg/api/status"])


if __name__ == "__main__":
    unittest.main()
