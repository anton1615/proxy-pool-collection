import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "pools", "adguard-pool"))

import adguardpool  # noqa: E402

ROW = {"email": "a@example.test", "proxy_user": "u" * 32,
       "proxy_pass": "p" * 16, "node": {"address": "2001:db8::1", "sni": "front.test"},
       "quota_gb": 4.0}


def row(email, address="2001:db8::1", sni="front.test", quota=4.0):
    item = dict(ROW, email=email, node={"address": address, "sni": sni},
                quota_gb=quota)
    return item


class FakeTLS:
    """把 TLS 換成直通，測試就不用自簽憑證。"""

    def wrap_socket(self, raw, server_hostname=None):
        self.seen = server_hostname
        return raw


class FakeNode:
    """一個會說 HTTP CONNECT 的假節點，記下它收到什麼。"""

    def __init__(self, status=200):
        self.status = status
        self.requests = []
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = conn.recv(4096)
            if not chunk:
                return
            head += chunk
        self.requests.append(head.decode("latin1"))
        if self.status != 200:
            conn.sendall(b"HTTP/1.1 %d Nope\r\n\r\n" % self.status)
            conn.close()
            return
        conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    return
                conn.sendall(b"echo:" + data)
        except OSError:
            return


class PoolCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="agpool-")
        self.ledger = os.path.join(self.dir, "accounts.jsonl")
        self.state = os.path.join(self.dir, "state.json")
        self.saved_tls = adguardpool.TLS
        adguardpool.TLS = FakeTLS()

    def tearDown(self):
        adguardpool.TLS = self.saved_tls

    def write_ledger(self, *rows):
        with open(self.ledger, "w", encoding="utf-8") as handle:
            for item in rows:
                handle.write(json.dumps(item) + "\n")

    def two_nodes(self):
        return (row("a@x.test"),
                row("b@x.test", address="2001:db8::2", sni="two.test"))

    def pool(self, dial=None):
        pool = adguardpool.Pool(state_path=self.state, ledger=self.ledger,
                                node_table="", front_base=0, bind_host="127.0.0.1",
                                dial=dial)
        pool.load().refresh(force=True)
        return pool

    def test_three_valid_rows_become_accounts(self):
        self.write_ledger(row("a@x.test"), row("b@x.test"), row("c@x.test"))
        pool = self.pool()
        self.assertEqual(len(pool.accounts), 3)
        self.assertEqual(pool.accounts["a@x.test"]["cap"], 4 * 1024 ** 3)
        self.assertEqual(pool.accounts["a@x.test"]["state"], "free")

    def test_bad_rows_are_skipped_with_reasons(self):
        self.write_ledger(row("a@x.test"),
                          dict(row("b@x.test"), proxy_pass=""),
                          row("c@x.test", quota=0),
                          dict(row("d@x.test"), quota_gb="n/a"))
        pool = self.pool()
        self.assertEqual(list(pool.accounts), ["a@x.test"])
        reasons = [s["reason"] for s in pool._skipped]
        self.assertIn("missing proxy credentials", reasons)
        self.assertIn("no quota left", reasons)
        self.assertIn("missing quota", reasons)

    def test_truncated_tail_keeps_earlier_accounts(self):
        self.write_ledger(row("a@x.test"))
        with open(self.ledger, "a", encoding="utf-8") as handle:
            handle.write('{"email": "b@x.test", "proxy_u')
        pool = self.pool()
        self.assertEqual(list(pool.accounts), ["a@x.test"])
        self.assertEqual(pool._skipped[0]["reason"], "not json")

    def test_refresh_only_rereads_a_changed_ledger(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        self.assertFalse(pool.refresh())
        self.write_ledger(row("a@x.test"), row("b@x.test"))
        self.assertTrue(pool.refresh())
        self.assertEqual(len(pool.accounts), 2)

    def test_state_round_trips_and_holds_no_credentials(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        body, code = pool.register("laptop")
        self.assertEqual(code, 200)
        with open(self.state, encoding="utf-8") as handle:
            saved = handle.read()
        self.assertNotIn(ROW["proxy_user"], saved)
        self.assertNotIn(ROW["proxy_pass"], saved)
        again = adguardpool.Pool(state_path=self.state, ledger=self.ledger,
                                 front_base=0).load()
        self.assertEqual(again.next_port, pool.next_port)
        self.assertEqual(again.clients["laptop"]["port"], body["port"])

    def test_bound_account_survives_a_ledger_without_it(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        pool.register("laptop")
        self.write_ledger(row("b@x.test"))
        pool.refresh()
        self.assertIn("a@x.test", pool.accounts)
        self.assertEqual(pool.accounts["a@x.test"]["state"], "bound")

    def test_dial_sends_basic_credential_and_target(self):
        node = FakeNode()
        account = {"email": "a@x.test", "user": "user1", "secret": "pass1"}
        sock = adguardpool.dial_node(account, {"address": "127.0.0.1",
                                               "port": node.port,
                                               "sni": "front.test"},
                                     "example.test:443")
        try:
            self.assertIn("CONNECT example.test:443", node.requests[0])
            self.assertIn("Proxy-Authorization: Basic dXNlcjE6cGFzczE=",
                          node.requests[0])
        finally:
            sock.close()

    def test_dial_407_is_account_death_and_403_is_node_failure(self):
        for status, error in ((407, adguardpool.AccountDead),
                              (403, adguardpool.NodeFailure)):
            node = FakeNode(status=status)
            with self.assertRaises(error):
                adguardpool.dial_node({"email": "a@x.test", "user": "u",
                                       "secret": "p"},
                                      {"address": "127.0.0.1", "port": node.port, "sni": "f"},
                                      "example.test:443")

    def test_http_connect_front_echoes_through_the_node(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            head = client.recv(4096)
            self.assertIn(b"200 Connection Established", head)
            client.sendall(b"ping")
            self.assertEqual(client.recv(4096), b"echo:ping")
        finally:
            client.close()
            pool.delete("laptop")

    def test_socks5_front_reaches_the_node(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"\x05\x01\x00")
            self.assertEqual(client.recv(2), b"\x05\x00")
            host = b"example.test"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host
                           + struct.pack("!H", 443))
            reply = client.recv(10)
            self.assertEqual(reply[1], 0)
            self.assertEqual(reply[3], 1)
            client.sendall(b"ping")
            self.assertEqual(client.recv(4096), b"echo:ping")
        finally:
            client.close()
            pool.delete("laptop")

    def test_bytes_are_counted_against_the_bound_account(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            client.recv(4096)
            client.sendall(b"12345")
            client.recv(4096)
            client.close()  # 尾數在收線時才落帳
            deadline = time.time() + 5
            while time.time() < deadline and pool.accounts["a@x.test"]["used"] < 10:
                time.sleep(0.02)
            self.assertGreaterEqual(pool.accounts["a@x.test"]["used"], 10)
        finally:
            pool.delete("laptop")

    def test_a_live_connection_keeps_its_account_across_a_swap(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            client.recv(4096)
            pool.accounts["a@x.test"]["used"] = pool.accounts["a@x.test"]["cap"]
            pool.swap("laptop", "quota")
            self.assertEqual(pool.clients["laptop"]["email"], "b@x.test")
            client.sendall(b"still-here")
            self.assertEqual(client.recv(4096), b"echo:still-here")
        finally:
            client.close()
            pool.delete("laptop")

    def test_register_is_idempotent_per_uid(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        first, code = pool.register("laptop")
        second, code2 = pool.register("laptop")
        self.assertEqual((code, code2), (200, 200))
        self.assertEqual(first["port"], second["port"])
        self.assertEqual(pool.accounts["a@x.test"]["state"], "bound")
        self.assertEqual(pool.accounts["b@x.test"]["state"], "free")
        pool.delete("laptop")

    def test_register_refuses_a_single_node_pool(self):
        self.write_ledger(row("a@x.test"))
        pool = self.pool()
        body, code = pool.register("laptop")
        self.assertEqual(code, 503)
        self.assertIn("node shortage", body["error"])
        self.assertEqual(pool.clients, {})

    def test_register_without_a_spare_account_reports_the_shortage(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        pool.register("laptop")
        pool.accounts["b@x.test"]["state"] = "exhausted"
        body, code = pool.register("desktop")
        self.assertEqual(code, 503)
        self.assertIn("no unused account", body["error"])
        self.assertEqual(len(pool.clients), 1)
        pool.delete("laptop")

    def test_quota_crossing_moves_new_connections_to_the_next_account(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        first, _ = pool.register("laptop")
        pool.accounts["a@x.test"]["used"] = int(
            pool.accounts["a@x.test"]["cap"] * 0.95)
        pool.add_bytes("a@x.test", 1)
        status = pool.status()
        client = status["clients"]["laptop"]
        self.assertEqual(client["port"], first["port"])
        self.assertEqual(pool.clients["laptop"]["email"], "b@x.test")
        self.assertEqual(client["previous"], "a***@x.test")
        self.assertNotIn("a@x.test", str(client))
        self.assertEqual(pool.accounts["a@x.test"]["state"], "exhausted")
        pool.delete("laptop")

    def test_407_marks_the_account_dead_and_swaps_the_client(self):
        self.write_ledger(*self.two_nodes())
        calls = []

        def dial(account, node, target):
            calls.append(account["email"])
            if account["email"] == "a@x.test":
                raise adguardpool.AccountDead("407")
            raise adguardpool.NodeFailure("stop here")

        pool = self.pool(dial=dial)
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            client.recv(4096)
        finally:
            client.close()
        deadline = time.time() + 5
        while time.time() < deadline and pool.accounts["a@x.test"]["state"] != "dead":
            time.sleep(0.02)
        self.assertEqual(pool.accounts["a@x.test"]["state"], "dead")
        self.assertEqual(pool.clients["laptop"]["email"], "b@x.test")
        self.assertIn("b@x.test", calls)
        pool.delete("laptop")

    def test_rotate_picks_a_different_node_and_needs_two(self):
        self.write_ledger(row("a@x.test", address="2001:db8::1", sni="one.test"),
                          row("b@x.test", address="2001:db8::2", sni="two.test"))
        pool = self.pool()
        body, _ = pool.register("laptop")
        before = pool.clients["laptop"]["node"]["address"]
        reply, code = pool.rotate("laptop")
        self.assertEqual(code, 200)
        self.assertNotEqual(pool.clients["laptop"]["node"]["address"], before)
        self.assertEqual(reply["port"], body["port"])
        pool.delete("laptop")

    def test_rotate_reports_a_node_shortage(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        pool.register("laptop")
        self.assertEqual(pool.rotate("laptop")[1], 200)
        reply, code = pool.rotate("laptop")
        self.assertEqual(code, 503)
        self.assertIn("node shortage", reply["error"])
        pool.delete("laptop")

    def test_delete_frees_the_port_and_the_account(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        first, _ = pool.register("laptop")
        pool.accounts["a@x.test"]["used"] = 10
        pool.delete("laptop")
        self.assertEqual(pool.accounts["a@x.test"]["state"], "free")
        self.assertEqual(pool.accounts["a@x.test"]["used"], 10)
        second, _ = pool.register("laptop")
        self.assertNotEqual(second["port"], first["port"])
        pool.delete("laptop")

    def test_restore_reopens_saved_ports_and_drops_missing_accounts(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        body, _ = pool.register("laptop")
        pool.register("desktop")
        for relay in pool.relays.values():
            relay.close()
        pool.relays = {}
        self.write_ledger(row("a@x.test"))
        again = adguardpool.Pool(state_path=self.state, ledger=self.ledger,
                                 front_base=0).load()
        again.refresh(force=True)
        again.restore()
        self.assertIn("laptop", again.relays)
        self.assertNotIn("desktop", again.clients)
        self.assertEqual(again.clients["laptop"]["port"], body["port"])
        for relay in again.relays.values():
            relay.close()

    def test_a_dead_account_with_no_spare_is_reported_not_reused(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        pool.register("laptop")
        pool.mark_dead(pool.accounts["a@x.test"], "407")
        pool.accounts["b@x.test"]["state"] = "exhausted"
        account, _ = pool.swap("laptop", "dead")
        self.assertIsNone(account, "swap 沒有備援時不能把已死的帳號交回去")
        pool.delete("laptop")

    def test_one_node_needs_two_failures_and_two_nodes_need_one_each(self):
        self.write_ledger(row("a@x.test"))
        pool = self.pool()
        account, node = pool.accounts["a@x.test"], pool.nodes[0]
        pool.note_node_failure(account, node, "tls")
        self.assertNotEqual(account["state"], "dead",
                            "單一節點第一次失敗還不該判死")
        pool.note_node_failure(account, node, "tls")
        self.assertEqual(account["state"], "dead")

        self.write_ledger(row("a@x.test", address="2001:db8::1", sni="one.test"),
                         row("b@x.test", address="2001:db8::2", sni="two.test"))
        self.state = os.path.join(self.dir, "state-two-nodes.json")  # dead 會黏在 state 上
        pool = self.pool()
        account = pool.accounts["a@x.test"]
        pool.note_node_failure(account, pool.nodes[0], "tls")
        self.assertNotEqual(account["state"], "dead")
        pool.note_node_failure(account, pool.nodes[1], "tls")
        self.assertEqual(account["state"], "dead",
                         "同一帳號在兩顆不同節點都失敗才算死")

    def test_a_successful_dial_clears_the_failure_counter(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        account, node = pool.accounts["a@x.test"], pool.nodes[0]
        pool.note_node_failure(account, node, "tls")
        pool.note_node_ok(account, node)
        pool.note_node_failure(account, node, "tls")
        self.assertNotEqual(account["state"], "dead",
                            "中間成功過就不算連續失敗")


    def test_metering_flushes_without_closing_the_connection(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        old, adguardpool.METER_FLUSH = adguardpool.METER_FLUSH, 4
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            client.recv(4096)
            client.sendall(b"0123456789")
            client.recv(4096)
            deadline = time.time() + 5
            while time.time() < deadline and pool.accounts["a@x.test"]["used"] < 4:
                time.sleep(0.02)
            self.assertGreaterEqual(pool.accounts["a@x.test"]["used"], 4)
        finally:
            adguardpool.METER_FLUSH = old
            client.close()
            pool.delete("laptop")

    def test_kill_idle_drops_an_established_connection(self):
        node = FakeNode()
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: adguardpool.dial_node(
            acct, {"address": "127.0.0.1", "port": node.port, "sni": "f"}, target))
        body, _ = pool.register("laptop")
        relay = pool.relays["laptop"]
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            client.recv(4096)
            self.assertEqual(len(relay.conns), 1)
            relay.kill_idle(0, 0)
            self.assertEqual(relay.conns, {})
            self.assertEqual(client.recv(4096), b"")  # 對面真的被關了
        finally:
            client.close()
            pool.delete("laptop")

    def test_exhausted_without_a_spare_refuses_and_says_so(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool(dial=lambda acct, nd, target: (_ for _ in ()).throw(
            adguardpool.NodeFailure("should not dial")))
        body, _ = pool.register("laptop")
        pool.accounts["a@x.test"]["used"] = pool.accounts["a@x.test"]["cap"]
        pool.accounts["b@x.test"]["state"] = "exhausted"
        pool.add_bytes("a@x.test", 1)
        self.assertEqual(pool.accounts["a@x.test"]["state"], "exhausted")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"CONNECT example.test:443 HTTP/1.1\r\n\r\n")
            reply = client.recv(4096)
        finally:
            client.close()
        self.assertIn(b"502", reply)
        label = pool.status()["clients"]["laptop"]["state_label"]
        self.assertEqual(label, "額度用盡且無備援")
        pool.delete("laptop")

    def test_socks5_client_gets_a_socks_error_not_http(self):
        self.write_ledger(*self.two_nodes())

        def broken(acct, nd, target):
            raise adguardpool.NodeFailure("nope")

        pool = self.pool(dial=broken)
        body, _ = pool.register("laptop")
        client = socket.create_connection(("127.0.0.1", body["port"]), timeout=5)
        try:
            client.sendall(b"\x05\x01\x00")
            client.recv(2)
            host = b"example.test"
            client.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host
                           + struct.pack("!H", 443))
            reply = client.recv(10)
        finally:
            client.close()
        self.assertEqual(reply[0], 5)
        self.assertEqual(reply[1], 5)  # REP=0x05 connection refused，不是 HTTP 502
        pool.delete("laptop")


    def test_subscription_names_the_registered_port(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        body, _ = pool.register("laptop")
        text = pool.subscription("laptop")
        self.assertIn("ag-laptop", text)
        self.assertIn("port: %d" % body["port"], text)
        self.assertIn("socks5", text)
        pool.delete("laptop")

    def test_month_rollover_clears_metering_and_lifts_exhausted(self):
        self.write_ledger(*self.two_nodes())
        pool = self.pool()
        pool.accounts["a@x.test"]["used"] = pool.accounts["a@x.test"]["cap"]
        pool.accounts["a@x.test"]["state"] = "exhausted"
        pool.month = "2000-01"
        self.assertTrue(pool.roll_month())
        self.assertEqual(pool.accounts["a@x.test"]["used"], 0)
        self.assertEqual(pool.accounts["a@x.test"]["state"], "free")


if __name__ == "__main__":
    unittest.main()
