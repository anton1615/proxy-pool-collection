"""Offline tests for the ipv.rent trial-proxy pool wrapper.

No network: the upstream is a local asyncio server that speaks the tiny
subset of HTTP CONNECT the front uses, and the quota probe is monkey-patched.
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "pools", "ipv-pool"))
import ipvpool  # noqa: E402


def account(username="u1", password="p1", **kw):
    return ipvpool.Account(username=username, password=password, **kw)


class StoreTest(unittest.TestCase):
    def test_ports_are_monotonic_and_stable(self):
        with tempfile.TemporaryDirectory() as d:
            s = ipvpool.Store(os.path.join(d, "db.sqlite"))
            p1 = s.next_port()
            p2 = s.next_port()
            self.assertEqual(p2, p1 + 1)
            inst = ipvpool.Instance(uid="a", public_port=p1, mode="rotating",
                                    protocol="http")
            s.put_instance(inst)
            again = ipvpool.Store(os.path.join(d, "db.sqlite"))
            self.assertEqual(again.instance("a").public_port, p1)
            self.assertGreater(again.next_port(), p2)


class AccountParseTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.accounts = os.path.join(self.dir.name, "accounts.jsonl")
        self.proxies = os.path.join(self.dir.name, "proxies.txt")
        rec = {"email": "a@b.c", "token": "jwt", "package_id": 7,
               "credentials": {"username": "u1", "password": "p1"},
               "connection_options": [
                   {"mode": "sticky", "protocol": "socks5", "host": "h", "port": 12000},
                   {"mode": "sticky", "protocol": "http", "host": "h", "port": 10000}],
               "traffic": {"purchased_gb": "0.100", "left_gb": "0.050"}}
        with open(self.accounts, "w") as fh:
            fh.write(json.dumps(rec) + "\n")
            fh.write("{not json}\n")
        with open(self.proxies, "w") as fh:
            fh.write("residential.ipv.rent:9000:u2:p2\n")
            fh.write("garbage\n")

    def tearDown(self):
        self.dir.cleanup()

    def args(self, **kw):
        ns = dict(accounts=self.accounts, proxies=self.proxies,
                  db=os.path.join(self.dir.name, "db.sqlite"),
                  log_dir=self.dir.name, bind_host="127.0.0.1",
                  allow_unprobed=False, rotate_below_mb=0.0,
                  rotate_after_mb=80.0, port_base=0, advertise_host="")
        ns.update(kw)
        return type("A", (), ns)()

    def test_parses_records_and_seed(self):
        w = ipvpool.Wrapper(self.args())
        self.assertEqual(w.read_accounts(), 6)
        a = w.accounts["u1:p1:sticky:socks5"]
        self.assertEqual(a.mode, "sticky")
        self.assertEqual(a.protocol, "socks5")
        self.assertEqual(a.port, 12000)
        self.assertEqual(a.quota_left_mb, 51.2)
        b = w.accounts["u2:p2:rotating:http"]
        self.assertEqual((b.mode, b.protocol, b.port), ("rotating", "http", 9000))
        self.assertIsNone(b.package_id)

    def test_unprobed_seed_is_not_usable_by_default(self):
        w = ipvpool.Wrapper(self.args())
        w.read_accounts()
        self.assertIsNone(w.allocate_account("x", "rotating", "http"))
        w2 = ipvpool.Wrapper(self.args(allow_unprobed=True))
        w2.read_accounts()
        got = w2.allocate_account("x", "rotating", "http")
        self.assertEqual(got.key, "u2:p2:rotating:http")

    def test_reload_keeps_probe_numbers(self):
        w = ipvpool.Wrapper(self.args())
        w.read_accounts()
        a = w.accounts["u1:p1:sticky:socks5"]
        a.quota_left_mb = 1.0
        a.probed_at = 123.0
        w.read_accounts()
        self.assertEqual(w.accounts["u1:p1:sticky:socks5"].quota_left_mb, 1.0)


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.accounts = os.path.join(self.dir.name, "accounts.jsonl")
        with open(self.accounts, "w") as fh:
            for i in range(3):
                fh.write(json.dumps({
                    "token": "t%d" % i, "package_id": i,
                    "credentials": {"username": "u%d" % i, "password": "p%d" % i},
                    "connection_options": [{"mode": "rotating", "protocol": "http"}],
                    "traffic": {"purchased_gb": "0.1", "left_gb": "0.1"}}) + "\n")
        self.loop = asyncio.new_event_loop()
        self.w = ipvpool.Wrapper(type("A", (), dict(
            accounts=self.accounts, proxies="", db=os.path.join(self.dir.name, "d.sqlite"),
            log_dir=self.dir.name, bind_host="127.0.0.1", allow_unprobed=False,
            rotate_below_mb=0.0, rotate_after_mb=0.0, port_base=0,
            advertise_host=""))())
        self.w.loop = self.loop
        self.w.read_accounts()
        for a in self.w.accounts.values():
            a.probed_at = 1.0     # pretend the probe ran
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
        self.loop.close()
        self.dir.cleanup()

    def run_async(self, coro):
        return self.loop.run_until_complete(coro)

    def free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def start_front(self, inst):
        # create_instance already started this uid's front; tests only need
        # a handle on it.
        return self.w.fronts[inst.uid]

    def test_register_assigns_one_account_per_uid(self):
        a = self.run_async(self.w.create_instance("a"))
        b = self.run_async(self.w.create_instance("b"))
        self.assertNotEqual(a.account.key, b.account.key)
        self.assertNotEqual(b.public_port, a.public_port)
        self.assertEqual(self.w.status()["accounts"]["assigned"], 2)

    def test_register_reuses_port_and_reassigns(self):
        a = self.run_async(self.w.create_instance("a"))
        port = a.public_port
        again = self.run_async(self.w.create_instance("a"))
        self.assertEqual(again.public_port, port)
        self.assertEqual(self.w.status()["accounts"]["assigned"], 1)

    def test_delete_releases_account(self):
        a = self.run_async(self.w.create_instance("a"))
        self.start_front(a)
        self.run_async(self.w.delete_instance("a"))
        self.assertEqual(self.w.status()["accounts"]["free"], 3)
        self.assertNotIn("a", self.w.instances)

    def test_rotate_moves_to_a_fresh_account(self):
        a = self.run_async(self.w.create_instance("a"))
        self.start_front(a)
        first = a.account.key
        b = self.run_async(self.w.rotate_instance("a"))
        self.assertNotEqual(b.account.key, first)
        self.assertEqual(b.swaps, 1)

    def test_rotate_needs_a_free_account(self):
        a = self.run_async(self.w.create_instance("a"))
        b = self.run_async(self.w.create_instance("b"))
        c = self.run_async(self.w.create_instance("c"))
        self.start_front(a)
        self.start_front(b)
        self.start_front(c)
        for acct in self.w.accounts.values():
            acct.quota_left_mb = 0.0
        with self.assertRaises(RuntimeError):
            self.run_async(self.w.rotate_instance("a"))
        self.assertEqual(a.swaps, 0)

    def test_check_rotations_swaps_dry_account(self):
        a = self.run_async(self.w.create_instance("a"))
        self.start_front(a)
        a.account.quota_left_mb = 0.0
        self.run_async(self.w.check_rotations())
        self.assertEqual(a.swaps, 1)
        self.assertGreater(a.account.quota_left_mb, 0.0)

    def test_used_bytes_trigger_rotation(self):
        self.w.args.rotate_after_mb = 1.0
        a = self.run_async(self.w.create_instance("a"))
        self.start_front(a)
        self.w.usage[a.account.key] = 1.5
        self.run_async(self.w.check_rotations())
        self.assertEqual(a.swaps, 1)

    def test_subscription_lists_nodes(self):
        a = self.run_async(self.w.create_instance("a"))
        self.start_front(a)
        text = self.w.mihomo_export()
        self.assertIn("type: http", text)
        self.assertIn(str(a.public_port), text)
        self.assertIn("ipv-a", text)
        self.assertIn("MATCH,ipv", text)


class EndToEndTest(unittest.TestCase):
    """Real front port in front of a fake upstream that demands no auth."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        self.port = self.up.server_address[1]
        self.accounts = os.path.join(self.dir.name, "accounts.jsonl")
        with open(self.accounts, "w") as fh:
            fh.write(json.dumps({
                "token": "t", "package_id": 1,
                "credentials": {"username": "u", "password": "p"},
                "connection_options": [{"mode": "rotating", "protocol": "http"}],
                "traffic": {"purchased_gb": "0.1", "left_gb": "0.1"}}) + "\n")
        self.loop = asyncio.new_event_loop()
        self.w = ipvpool.Wrapper(type("A", (), dict(
            accounts=self.accounts, proxies="", db=os.path.join(self.dir.name, "d.sqlite"),
            log_dir=self.dir.name, bind_host="127.0.0.1", allow_unprobed=True,
            rotate_below_mb=0.0, rotate_after_mb=0.0, port_base=0,
            advertise_host=""))())
        self.w.loop = self.loop
        self.w.read_accounts()
        self.w.accounts["u:p:rotating:http"].host = "127.0.0.1"
        self.w.accounts["u:p:rotating:http"]._port_override = self.port

    def tearDown(self):
        self.up.shutdown()
        self.loop.close()
        self.dir.cleanup()

    def test_http_connect_tunnel(self):
        inst = self.loop.run_until_complete(self.w.create_instance("e2e"))
        # create_instance already started this uid's front on the public port.
        got = self.loop.run_until_complete(_http_get(inst.public_port))
        self.assertEqual(got, b"pong")
        self.loop.run_until_complete(self.w.delete_instance("e2e"))
        self.assertGreater(self.w.usage.get("u:p:rotating:http", 0.0), 0.0)


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_CONNECT(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"pong")
        self.close_connection = True


async def _http_get(port):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
    await writer.drain()
    head = await reader.readuntil(b"\r\n\r\n")
    assert b" 200" in head, head
    body = await reader.read(4)
    writer.close()
    return body


if __name__ == "__main__":
    unittest.main()