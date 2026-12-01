import contextlib
import io
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
from gateway import config, profile, relay  # noqa: E402

PREFIX = "abcdef12-3456-789a-bcde-f01234567890"
# A WebSocket upgrade whose method and target are filled in per request.
UPGRADE = ("%s %s HTTP/1.1\r\n"
           "Host: gateway.test\r\n"
           "Connection: Upgrade\r\n"
           "Upgrade: websocket\r\n"
           "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
           "Sec-WebSocket-Version: 13\r\n\r\n")
PLAIN = UPGRADE.replace("Connection: Upgrade\r\nUpgrade: websocket\r\n", "")
SWITCHING = (b"HTTP/1.1 101 Switching Protocols\r\n"
             b"Upgrade: websocket\r\n"
             b"Connection: Upgrade\r\n"
             b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n")
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
EVENT_LINE = re.compile(
    r"^ppc gateway \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z event=\S+ method=\S+ "
    r"route=(?:relay|rejected) status=\d+ dur=\d+\.\d{3}(?: pool=\S+ uid=\S+)?$")
# What the stub listeners observed: (instance, "head" with its bytes, or "eof" with its time).
EVENTS = []


def make_config(**overrides):
    cfg = {
        "prefix": PREFIX,
        "vless_uuid": "66666666-7777-8888-9999-000000000000",
        "basic_user": "owner",
        "basic_pass": "correct horse battery",
        "age_recipient": "age1" + "q" * 58,
        "shell_url": "http://127.0.0.1:1",
        "public_host": "gateway.test",
        "public_port": 8443,
        "http_port": 0,
        "relay_port": 0,
        "state_dir": os.path.join(tempfile.gettempdir(), "ppc-gateway-test-state"),
        "mihomo_bin": "",
        "controller_port": 0,
        "listener_port_base": 10000,
        "listener_port_max": 10100,
        "http_max_connections": 32,
        "relay_max_connections": 64,
        "header_timeout": 5,
        "idle_timeout": 30,
        "max_body_bytes": 1024,
    }
    cfg.update(overrides)
    return config.validate(cfg)


def upgrade(cfg, pool="foxy", uid="alpha", query="", after=b"", method="GET", headers=UPGRADE):
    """A handshake for one instance's node path; the query and the bytes after the head are kept."""
    return (headers % (method, profile.node_path(pool, uid, cfg) + query)).encode() + after


def start_listener(instance, answer=SWITCHING):
    """A stub VLESS listener on a loopback port of its own. It reads the head raw,
    answers it, echoes what follows, and notes in EVENTS what reached it and when it ended."""
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args):
            pass

        def handle(self):
            raw = b""
            while b"\r\n\r\n" not in raw:
                block = self.connection.recv(4096)
                if not block:
                    return
                raw += block
            head, _, rest = raw.partition(b"\r\n\r\n")
            EVENTS.append((instance, "head", head + b"\r\n\r\n"))
            self.connection.sendall(answer)
            if rest:
                self.connection.sendall(rest)
            while True:
                data = self.connection.recv(4096)
                if not data:
                    EVENTS.append((instance, "eof", time.monotonic()))
                    return
                self.connection.sendall(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    # A connection the relay left open must not hold server_close() here.
    srv.block_on_close = False
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def stop_listener(srv):
    srv.shutdown()
    srv.server_close()


def free_port():
    """A loopback port nothing listens on: a connection to it is refused."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class StandIn:
    """Stands in for the mihomo manager: the snapshot the relay reads, and a recording report_dead."""

    def __init__(self, listeners):
        self.listeners = listeners
        self.dead = []

    def report_dead(self):
        self.dead.append(time.monotonic())


class Running:
    """A relay started from a validated config on a loopback socket bound to port 0."""

    def __init__(self, listeners, **overrides):
        self.mihomo = StandIn(listeners)
        self.cfg = make_config(**overrides)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.relay = relay.Relay(self.sock, self.cfg, self.mihomo)
        self.relay.start()

    def close(self):
        self.relay.close()


def connect(port):
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def read_close(sock, timeout=5):
    """Read until the peer closes the connection; a timeout fails the test."""
    sock.settimeout(timeout)
    data = b""
    while True:
        try:
            block = sock.recv(4096)
        except ConnectionResetError:
            return data
        if not block:
            return data
        data += block


def recv_exact(sock, length):
    """The next length bytes; a peer that closes earlier fails the test."""
    data = b""
    while len(data) < length:
        block = sock.recv(length - len(data))
        if not block:
            raise AssertionError("peer closed after %d of %d bytes" % (len(data), length))
        data += block
    return data


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached within %ss" % timeout)
        time.sleep(0.01)


class RelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.alpha = start_listener("foxy/alpha")
        cls.beta = start_listener("urn/beta")
        cls.refused = free_port()

    @classmethod
    def tearDownClass(cls):
        stop_listener(cls.alpha)
        stop_listener(cls.beta)

    def setUp(self):
        EVENTS.clear()

    def start(self, listeners=None, **overrides):
        running = Running({"foxy/alpha": self.alpha.server_address[1],
                           "urn/beta": self.beta.server_address[1]} if listeners is None else listeners,
                          **overrides)
        self.addCleanup(running.close)
        return running

    def heads(self, instance):
        return [entry[2] for entry in EVENTS if entry[:2] == (instance, "head")]

    def opens(self, running, cfg_args=(), **kwargs):
        """A client connection that completed its handshake and read the 101."""
        sock = connect(running.port)
        self.addCleanup(sock.close)
        head = upgrade(running.cfg, *cfg_args, **kwargs)
        sock.sendall(head)
        self.assertEqual(recv_exact(sock, len(SWITCHING)), SWITCHING)
        return sock

    def test_handshake_reaches_its_listener_byte_identical_and_bytes_flow_both_ways(self):
        r = self.start()
        for pool, uid in [("foxy", "alpha"), ("urn", "beta")]:
            with self.subTest("%s/%s" % (pool, uid)):
                sock = connect(r.port)
                self.addCleanup(sock.close)
                head = upgrade(r.cfg, pool, uid)
                sock.sendall(head)
                self.assertEqual(recv_exact(sock, len(SWITCHING)), SWITCHING)
                for sent in [b"VLESS request with the UUID", bytes(range(256)) * 9]:
                    sock.sendall(sent)
                    self.assertEqual(recv_exact(sock, len(sent)), sent)
                sock.close()
                self.assertEqual(self.heads("%s/%s" % (pool, uid)), [head])
        self.assertEqual(self.heads("foxy/beta"), [])
        self.assertEqual(self.heads("urn/alpha"), [])

    def test_query_and_bytes_after_the_head_reach_the_listener_byte_identical(self):
        r = self.start()
        cases = {"query": upgrade(r.cfg, query="?ed=2048"),
                 "percent in the query": upgrade(r.cfg, query="?a=%2F"),
                 "bytes after the head": upgrade(r.cfg, after=bytes(range(64)) + b"early data")}
        for label, head in cases.items():
            with self.subTest(label):
                sock = connect(r.port)
                self.addCleanup(sock.close)
                sock.sendall(head)
                _, _, after = head.partition(b"\r\n\r\n")
                self.assertEqual(recv_exact(sock, len(SWITCHING)), SWITCHING)
                self.assertEqual(recv_exact(sock, len(after)), after)
                sock.close()
                self.assertEqual(self.heads("foxy/alpha")[-1:], [head.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"])

    def test_handshake_whose_terminator_arrives_in_a_second_read_is_relayed(self):
        r = self.start()
        head = upgrade(r.cfg)
        sock = connect(r.port)
        self.addCleanup(sock.close)
        sock.sendall(head[:-2])
        time.sleep(0.2)
        sock.sendall(head[-2:])
        self.assertEqual(recv_exact(sock, len(SWITCHING)), SWITCHING)
        self.assertEqual(self.heads("foxy/alpha"), [head])

    def test_unserved_request_gets_the_same_404_and_no_listener_is_reached(self):
        r = self.start()
        wrong_prefix = PREFIX[:-1] + ("1" if PREFIX[-1] != "1" else "2")
        cases = {
            "unknown instance": upgrade(r.cfg, uid="nope"),
            "wrong pool": upgrade(r.cfg, pool="urn", uid="alpha"),
            "missing prefix": (UPGRADE % ("GET", "/vless/foxy/alpha")).encode(),
            "wrong prefix": (UPGRADE % ("GET", "/%s/vless/foxy/alpha" % wrong_prefix)).encode(),
            "not an upgrade": upgrade(r.cfg, headers=PLAIN),
            "not a GET": upgrade(r.cfg, method="POST"),
        }
        answers = {}
        for label, head in cases.items():
            with self.subTest(label):
                sock = connect(r.port)
                self.addCleanup(sock.close)
                sock.sendall(head)
                answers[label] = read_close(sock)
                self.assertTrue(answers[label].startswith(b"HTTP/1.1 404 "), answers[label][:64])
        self.assertEqual(len(set(answers.values())), 1)
        answer = answers["unknown instance"]
        self.assertTrue(answer.endswith(b"\r\n\r\n"))
        self.assertNotIn(b"server:", answer.lower())
        self.assertEqual(EVENTS, [])
        self.assertEqual(r.mihomo.dead, [])

    def test_refused_listener_yields_502_a_close_and_a_dead_report(self):
        r = self.start({"foxy/alpha": self.refused})
        sock = connect(r.port)
        self.addCleanup(sock.close)
        sock.sendall(upgrade(r.cfg))
        answer = read_close(sock)
        self.assertTrue(answer.startswith(b"HTTP/1.1 502 "), answer[:64])
        self.assertTrue(answer.endswith(b"\r\n\r\n"))
        self.assertNotIn(b"server:", answer.lower())
        self.assertEqual(len(r.mihomo.dead), 1)

    def test_listener_answering_200_instead_of_101_closes_both_sides(self):
        plain = start_listener("foxy/alpha", OK)
        self.addCleanup(stop_listener, plain)
        r = self.start({"foxy/alpha": plain.server_address[1]})
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            sock = connect(r.port)
            self.addCleanup(sock.close)
            sock.sendall(upgrade(r.cfg))
            self.assertEqual(read_close(sock), b"")
            # The relay logs once its handler ends, a moment after the client's close.
            wait_until(lambda: len(log.getvalue().splitlines()) == 1)
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=relay method=GET route=relay status=200 "
                         r"dur=\d+\.\d{3} pool=foxy uid=alpha\n\Z")
        wait_until(lambda: [entry[1] for entry in EVENTS] == ["head", "eof"])

    def test_partial_header_is_closed_within_header_timeout(self):
        r = self.start(header_timeout=1)
        sock = connect(r.port)
        self.addCleanup(sock.close)
        started = time.monotonic()
        sock.sendall(b"GET /" + PREFIX.encode() + b"/vless/foxy/alpha HTTP/1.1\r\nHost: gateway.test\r\n")
        # The rest of the head is waited for until the deadline: the connection is still open.
        sock.settimeout(0.4)
        with self.assertRaises(TimeoutError):
            sock.recv(1)
        self.assertEqual(read_close(sock), b"")
        self.assertLessEqual(time.monotonic() - started, 1 + 1.5)
        self.assertEqual(EVENTS, [])

    def test_head_over_the_size_cap_is_closed_before_the_deadline(self):
        r = self.start(header_timeout=30)
        sock = connect(r.port)
        self.addCleanup(sock.close)
        # A head that never ends, longer than the relay reads: the size cap closes it, not the deadline.
        sock.sendall(b"X-Pad: " + b"x" * relay.MAX_HEAD_BYTES)
        self.assertEqual(read_close(sock, timeout=5), b"")
        self.assertEqual(EVENTS, [])

    def test_splice_left_idle_is_closed_within_idle_timeout(self):
        r = self.start(idle_timeout=1)
        sock = self.opens(r)
        # Bytes on either side keep it open past one idle timeout.
        for _ in range(4):
            sock.sendall(b"still here")
            self.assertEqual(recv_exact(sock, 10), b"still here")
            time.sleep(0.4)
        started = time.monotonic()
        self.assertEqual(read_close(sock), b"")
        self.assertLessEqual(time.monotonic() - started, 1 + 1.5)
        wait_until(lambda: [entry[1] for entry in EVENTS] == ["head", "eof"])
        wait_until(lambda: r.relay.live == 0)

    def test_client_closing_midstream_closes_the_upstream_side(self):
        r = self.start()
        sock = self.opens(r)
        sock.sendall(b"last bytes")
        self.assertEqual(recv_exact(sock, 10), b"last bytes")
        sock.close()
        # The idle timeout is 30 seconds: the listener's end is the client's close.
        wait_until(lambda: [entry[1] for entry in EVENTS] == ["head", "eof"])
        wait_until(lambda: r.relay.live == 0)

    def test_connection_cap_closes_the_extra_connection_without_a_thread(self):
        r = self.start(relay_max_connections=2, header_timeout=30)
        held = [connect(r.port) for _ in range(2)]
        for s in held:
            self.addCleanup(s.close)
        wait_until(lambda: r.relay.live == 2)
        # A connection counts as live at accept, before its thread runs: wait for both threads.
        wait_until(lambda: None not in {t.ident for t in threading.enumerate()})
        threads_before = {t.ident for t in threading.enumerate()}
        extra = connect(r.port)
        self.addCleanup(extra.close)
        self.assertEqual(read_close(extra, timeout=3), b"")
        time.sleep(0.2)
        self.assertLessEqual({t.ident for t in threading.enumerate()}, threads_before)
        # A released slot lets the next connection in, and the count empties as each one ends.
        held[0].close()
        wait_until(lambda: r.relay.live == 1)
        sock = self.opens(r)
        sock.sendall(b"ping")
        self.assertEqual(recv_exact(sock, 4), b"ping")
        sock.close()
        held[1].close()
        wait_until(lambda: r.relay.live == 0)

    def test_log_holds_one_line_per_connection_and_never_the_path(self):
        r = self.start()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            sock = self.opens(r, ("urn", "beta"))
            sock.sendall(b"x")
            self.assertEqual(recv_exact(sock, 1), b"x")
            sock.close()
            wait_until(lambda: len(log.getvalue().splitlines()) == 1)
            sock = connect(r.port)
            self.addCleanup(sock.close)
            sock.sendall(upgrade(r.cfg, uid="nope"))
            read_close(sock)
            wait_until(lambda: len(log.getvalue().splitlines()) == 2)
        lines = log.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, EVENT_LINE)
            self.assertNotIn(PREFIX, line)
            self.assertNotIn("vless/", line)
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0],
                         r"event=relay method=GET route=relay status=101 dur=\d+\.\d{3} pool=urn uid=beta$")
        self.assertRegex(lines[1],
                         r"event=relay method=GET route=rejected status=404 dur=\d+\.\d{3}$")

    def test_close_stops_accepting_and_no_relay_thread_remains(self):
        r = self.start()
        sock = self.opens(r)
        r.relay.close()
        self.assertEqual(read_close(sock), b"")
        self.assertEqual(r.relay.live, 0)
        self.assertFalse([t for t in threading.enumerate() if t.name.startswith("relay")])
        with self.assertRaises(ConnectionRefusedError):
            connect(r.port)


if __name__ == "__main__":
    unittest.main()
