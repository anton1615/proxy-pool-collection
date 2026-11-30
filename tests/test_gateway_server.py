import ast
import base64
import contextlib
import http.client
import io
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
from gateway import config, main, server  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY_DIR = os.path.join(REPO, "webui", "gateway")
PREFIX = "abcdef12-3456-789a-bcde-f01234567890"
USER, PASSWORD = "owner", "correct horse battery"
CREDENTIAL = USER.encode() + b":" + PASSWORD.encode()
CHALLENGE = 'Basic realm="ppc", charset="UTF-8"'
SAFE_HEADERS = {"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store"}
EVENT_LINE = re.compile(
    r"^ppc gateway \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z event=\S+ method=\S+ "
    r"route=(?:sub|proxy|relay|rejected) status=\d+ dur=\d+\.\d{3}(?: path=\S+)?$")


class EchoHandler(BaseHTTPRequestHandler):
    """Stands in for the shell; nothing may reach it in this unit."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def _echo(self):
        length = int(self.headers.get("Content-Length") or 0)
        EchoHandler.seen.append((self.command, self.path, self.rfile.read(length)))
        body = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_HEAD = do_POST = do_PUT = _echo


def start_echo():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), EchoHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def make_config(**overrides):
    cfg = {
        "prefix": PREFIX,
        "vless_uuid": "66666666-7777-8888-9999-000000000000",
        "basic_user": USER,
        "basic_pass": PASSWORD,
        "age_recipient": "age1" + "q" * 58,
        "shell_url": "http://127.0.0.1:1",
        "public_host": "gateway.test",
        "public_port": 443,
        "http_port": 0,
        "relay_port": 0,
        "state_dir": os.path.join(tempfile.gettempdir(), "ppc-gateway-test-state"),
        "mihomo_bin": "mihomo",
        "controller_port": 0,
        "listener_port_base": 40000,
        "listener_port_max": 40100,
        "http_max_connections": 32,
        "relay_max_connections": 64,
        "header_timeout": 5,
        "idle_timeout": 900,
        "max_body_bytes": 1024,
    }
    cfg.update(overrides)
    return config.validate(cfg)


def request(port, method, target, auth=None, headers=None):
    hdrs = dict(headers or {})
    if auth is not None:
        hdrs["Authorization"] = "Basic " + base64.b64encode(auth).decode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, target, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def connect(port):
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def read_close(sock, timeout=5):
    """Read until the server closes the connection; a timeout fails the test."""
    sock.settimeout(timeout)
    data = b""
    while True:
        try:
            chunk = sock.recv(4096)
        except ConnectionResetError:
            return data
        if not chunk:
            return data
        data += chunk


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached within %ss" % timeout)
        time.sleep(0.01)


class Gateway:
    """A gateway started from a validated config, with its own lifetime."""

    def __init__(self, cfg):
        self.http, self.relay = main.start(cfg)
        self.port = self.http.server_address[1]
        self.relay_port = self.relay.getsockname()[1]
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.relay.close()
        self.thread.join(5)


class GatewayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ppc-gateway-test-")
        cls.echo = start_echo()
        cls.gw = Gateway(make_config(shell_url="http://127.0.0.1:%d" % cls.echo.server_address[1]))

    @classmethod
    def tearDownClass(cls):
        cls.gw.close()
        cls.echo.shutdown()
        cls.echo.server_close()
        cls.tmp.cleanup()

    def start_gateway(self, **overrides):
        gw = Gateway(make_config(**overrides))
        self.addCleanup(gw.close)
        return gw

    def basic(self, user, password):
        return "Basic " + base64.b64encode(user.encode() + b":" + password.encode()).decode()

    def assert_empty(self, status, headers, body, expected):
        self.assertEqual(status, expected)
        self.assertEqual(body, b"")
        self.assertNotIn("Server", headers)
        for name, value in SAFE_HEADERS.items():
            self.assertEqual(headers.get(name), value)

    def test_without_prefix_gets_empty_404_and_no_upstream_contact(self):
        for target in ["/", "/pools.js", "/p/urn/status", "/%s" % PREFIX[:-1], "/zz-%d" % time.time_ns()]:
            with self.subTest(target=target):
                status, headers, body = request(self.gw.port, "GET", target, auth=CREDENTIAL)
                self.assert_empty(status, headers, body, 404)
                self.assertNotIn("WWW-Authenticate", headers)
        self.assertEqual(EchoHandler.seen, [])

    def test_gate_rejects_non_canonical_targets(self):
        p = PREFIX
        for target in ["/" + p.upper(), "/%61" + p[1:], "/" + p + "//p/urn/status",
                       "//" + p, "/" + p + "/../x", "http://127.0.0.1/" + p + "/x"]:
            with self.subTest(target=target):
                status, headers, body = request(self.gw.port, "GET", target, auth=CREDENTIAL)
                self.assert_empty(status, headers, body, 404)
                self.assertNotIn("WWW-Authenticate", headers)
        self.assertEqual(EchoHandler.seen, [])

    def test_under_prefix_without_credential_gets_401(self):
        for target in ["/" + PREFIX, "/" + PREFIX + "/", "/" + PREFIX + "/p/urn/status",
                       "/" + PREFIX + "/p/urn/"]:
            with self.subTest(target=target):
                status, headers, body = request(self.gw.port, "GET", target)
                self.assert_empty(status, headers, body, 401)
                self.assertEqual(headers.get("WWW-Authenticate"), CHALLENGE)
        self.assertEqual(EchoHandler.seen, [])

    def test_bad_credentials_get_401(self):
        target = "/" + PREFIX + "/p/urn/status"
        for label, value in [("wrong password", self.basic(USER, "nope")),
                             ("wrong user", self.basic("nobody", PASSWORD)),
                             ("malformed base64", "Basic !!!"),
                             ("missing colon", "Basic " + base64.b64encode(USER.encode()).decode()),
                             ("empty password", self.basic(USER, ""))]:
            with self.subTest(label):
                status, headers, body = request(self.gw.port, "GET", target,
                                                headers={"Authorization": value})
                self.assert_empty(status, headers, body, 401)
                self.assertEqual(headers.get("WWW-Authenticate"), CHALLENGE)
        self.assertEqual(EchoHandler.seen, [])

    def test_right_credential_reaches_next_step(self):
        seen = []
        original = server.Handler._under_prefix

        def spy(handler, method, rest, query):
            seen.append((method, rest, query))
            return original(handler, method, rest, query)

        server.Handler._under_prefix = spy
        try:
            status, headers, body = request(self.gw.port, "GET", "/%s/p/urn/status?uid=a" % PREFIX,
                                            auth=CREDENTIAL)
        finally:
            server.Handler._under_prefix = original
        self.assertEqual(seen, [("GET", "p/urn/status", "uid=a")])
        self.assertNotIn(status, (404, 401))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertEqual(body, b"")

    def test_percent_encoded_query_passes_the_gate_unchanged(self):
        # The grammar guards the path; the query reaches the shell byte for byte.
        seen = []
        original = server.Handler._under_prefix

        def spy(handler, method, rest, query):
            seen.append((method, rest, query))
            return original(handler, method, rest, query)

        server.Handler._under_prefix = spy
        try:
            request(self.gw.port, "GET",
                    "/%s/p/urn/rotate?uid=a%%2Fb&c=%%E4%%B8%%AD" % PREFIX, auth=CREDENTIAL)
        finally:
            server.Handler._under_prefix = original
        self.assertEqual(seen, [("GET", "p/urn/rotate", "uid=a%2Fb&c=%E4%B8%AD")])

    def test_directory_form_passes_the_gate(self):
        seen = []
        original = server.Handler._under_prefix

        def spy(handler, method, rest, query):
            seen.append(rest)
            return original(handler, method, rest, query)

        server.Handler._under_prefix = spy
        try:
            for target in ["/" + PREFIX + "/", "/" + PREFIX + "/p/urn/"]:
                request(self.gw.port, "GET", target, auth=CREDENTIAL)
        finally:
            server.Handler._under_prefix = original
        self.assertEqual(seen, ["", "p/urn/"])

    def test_connection_cap_closes_extra_connection_without_thread(self):
        gw = self.start_gateway(http_max_connections=2, header_timeout=30)
        held = [connect(gw.port) for _ in range(2)]
        for s in held:
            self.addCleanup(s.close)
        wait_until(lambda: gw.http.live == 2)
        threads_before = {t.ident for t in threading.enumerate()}
        extra = connect(gw.port)
        self.addCleanup(extra.close)
        self.assertEqual(read_close(extra, timeout=3), b"")
        time.sleep(0.2)
        self.assertLessEqual({t.ident for t in threading.enumerate()}, threads_before)
        # A released slot lets the next connection in.
        held[0].close()
        wait_until(lambda: gw.http.live == 1)
        self.assert_empty(*request(gw.port, "GET", "/"), 404)

    def test_dripping_headers_closed_within_header_deadline(self):
        gw = self.start_gateway(header_timeout=1)
        sock = connect(gw.port)
        self.addCleanup(sock.close)
        stop = threading.Event()

        def drip():
            for byte in b"ET / HTTP/1.1\r\nHost: x\r\n":
                if stop.wait(1):
                    return
                try:
                    sock.sendall(bytes([byte]))
                except OSError:
                    return

        started = time.monotonic()
        sock.sendall(b"G")
        threading.Thread(target=drip, daemon=True).start()
        try:
            data = read_close(sock, timeout=5)
        finally:
            stop.set()
        elapsed = time.monotonic() - started
        self.assertEqual(data, b"")
        self.assertLessEqual(elapsed, 1 + 1.5)

    def test_body_over_cap_refused_unread(self):
        gw = self.start_gateway(max_body_bytes=8)
        target = "/" + PREFIX + "/p/urn/register"
        status, headers, body = request(gw.port, "POST", target, auth=CREDENTIAL,
                                        headers={"Content-Length": "9"})
        self.assert_empty(status, headers, body, 413)
        self.assertEqual(headers.get("Connection"), "close")
        status, headers, body = request(gw.port, "POST", target, auth=CREDENTIAL,
                                        headers={"Content-Length": "8"})
        self.assert_empty(status, headers, body, 502)
        self.assertEqual(headers.get("Connection"), "close")
        status, headers, body = request(gw.port, "POST", target, auth=CREDENTIAL,
                                        headers={"Content-Length": "eight"})
        self.assert_empty(status, headers, body, 400)
        status, headers, body = request(gw.port, "POST", target,
                                        headers={"Content-Length": "9"})
        self.assert_empty(status, headers, body, 401)

    def test_log_holds_no_secret_or_request_line(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assert_empty(*request(self.gw.port, "GET", "/nope"), 404)
            self.assert_empty(*request(self.gw.port, "GET", "/" + PREFIX), 401)
            self.assert_empty(*request(self.gw.port, "GET", "/" + PREFIX + "/p/urn/status",
                                       headers={"Authorization": self.basic(USER, "nope")}), 401)
            self.assert_empty(*request(self.gw.port, "HEAD", "/" + PREFIX + "/p/urn/status?uid=a",
                                       auth=CREDENTIAL), 502)
            self.assert_empty(*request(self.gw.port, "PUT", "/" + PREFIX + "/p/urn/x?y=2",
                                       auth=CREDENTIAL), 502)
            self.assert_empty(*request(self.gw.port, "POST", "/" + PREFIX + "/p/urn/register",
                                       auth=CREDENTIAL, headers={"Content-Length": "1025"}), 413)
            self.assert_empty(*request(self.gw.port, "FROB", "/"), 501)
        lines = log.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, EVENT_LINE)
        self.assertEqual(len(lines), 7)
        for line in lines:
            for secret in [PREFIX, PASSWORD, "Authorization", "Basic ", "HTTP/1.1", '"GET', "GET /"]:
                self.assertNotIn(secret, line)
        self.assertRegex(lines[0], r"method=GET route=rejected status=404 dur=\d+\.\d{3}$")
        self.assertRegex(lines[1], r"method=GET route=rejected status=401 dur=\d+\.\d{3}$")
        self.assertRegex(lines[2], r"method=GET route=rejected status=401 dur=\d+\.\d{3}$")
        self.assertRegex(lines[3], r"method=HEAD route=proxy status=502 dur=\d+\.\d{3} path=/p/urn/status$")
        self.assertRegex(lines[4], r"method=PUT route=proxy status=502 dur=\d+\.\d{3} path=/p/urn/x$")
        self.assertRegex(lines[5], r"method=POST route=proxy status=413 dur=\d+\.\d{3} path=/p/urn/register$")
        self.assertRegex(lines[6], r"method=FROB route=rejected status=501 dur=\d+\.\d{3}$")
        for dropped in ["uid=a", "y=2", "/" + PREFIX]:
            self.assertNotIn(dropped, log.getvalue())

    def test_startup_fails_on_bad_config(self):
        with open(os.path.join(GATEWAY_DIR, "config.example.json"), encoding="utf-8") as fh:
            example = json.load(fh)
        cases = {
            "example values": example,
            "malformed uuid": dict(make_config(), prefix="not-a-uuid"),
            "uppercase prefix": dict(make_config(), prefix=PREFIX.upper()),
            "empty basic_pass": dict(make_config(), basic_pass=""),
            "missing key": {k: v for k, v in make_config().items() if k != "relay_port"},
            "non-integer port": dict(make_config(), relay_port="8080"),
            "not an age1 recipient": dict(make_config(), age_recipient="age1" + "Q" * 58),
        }
        for label, cfg in cases.items():
            with self.subTest(label):
                with self.assertRaises(config.ConfigError):
                    config.validate(cfg)
        example = os.path.join(GATEWAY_DIR, "config.example.json")
        for env in [{"PPC_GATEWAY_CONFIG": example}, {}]:
            with self.subTest(env=env):
                with mock.patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(SystemExit):
                        main.main()

    def test_example_config_parses_with_schema_keys(self):
        with open(os.path.join(GATEWAY_DIR, "config.example.json"), encoding="utf-8") as fh:
            example = json.load(fh)
        self.assertEqual(list(example)[0], "_about")
        self.assertEqual(set(example), set(config.KEYS) | {"_about"})
        self.assertEqual(example["idle_timeout"], 900)

    def test_gateway_modules_import_stdlib_only(self):
        for name in sorted(os.listdir(GATEWAY_DIR)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(GATEWAY_DIR, name), encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=name)
            imported = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    imported.add(node.module.split(".")[0])
            self.assertFalse(imported - sys.stdlib_module_names, "%s: %s" % (name, imported))

    def test_no_response_names_the_server(self):
        for method, target, headers in [("GET", "/", None), ("GET", "/" + PREFIX, None),
                                        ("GET", "/" + PREFIX + "/x", {"Authorization": self.basic(USER, PASSWORD)})]:
            status, hdrs, body = request(self.gw.port, method, target, headers=headers)
            self.assertNotIn("Server", hdrs)
            self.assertEqual(body, b"")
        sock = connect(self.gw.port)
        self.addCleanup(sock.close)
        sock.sendall(b"FROB / HTTP/1.1\r\nHost: x\r\n\r\n")
        data = read_close(sock)
        self.assertRegex(data, b"^HTTP/1.1 501 ")
        self.assertTrue(data.endswith(b"\r\n\r\n"))
        self.assertNotIn(b"server:", data.lower())
        self.assertNotIn(b"python", data.lower())
        for name, value in SAFE_HEADERS.items():
            self.assertIn(("%s: %s\r\n" % (name, value)).encode(), data)
        # A request line the stdlib cannot parse is answered before its version
        # is known, so the library sends nothing at all.
        for raw in [b"GARBAGE\r\n\r\n", b"GET / HTTP/2.0\r\n\r\n"]:
            with self.subTest(raw=raw):
                sock = connect(self.gw.port)
                self.addCleanup(sock.close)
                sock.sendall(raw)
                self.assertEqual(read_close(sock), b"")

    def test_starts_on_port_zero_and_second_gateway_stops_at_bind(self):
        cfg = make_config()
        gw = Gateway(cfg)
        self.addCleanup(gw.close)
        self.assertNotEqual(gw.port, 0)
        self.assertNotEqual(gw.relay_port, 0)
        with self.assertRaises(OSError):
            main.start(make_config(http_port=gw.port))
        # The HTTP port binds first; the relay port in use must release it again.
        spare = socket.socket()
        spare.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        spare.bind(("127.0.0.1", 0))
        spare_port = spare.getsockname()[1]
        spare.close()
        with self.assertRaises(OSError):
            main.start(make_config(http_port=spare_port, relay_port=gw.relay_port))
        spare = socket.socket()
        spare.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        spare.bind(("127.0.0.1", spare_port))
        spare.close()
        gw.close()
        self.assertFalse(gw.thread.is_alive())
        for port in [gw.port, gw.relay_port]:
            probe = socket.socket()
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            probe.bind(("127.0.0.1", port))
            probe.close()

    def test_main_command_serves_and_stops_on_interrupt(self):
        cfg = dict(make_config(), _about="copied from the example")
        path = os.path.join(self.tmp.name, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        env = dict(os.environ, PPC_GATEWAY_CONFIG=path)
        proc = subprocess.Popen([sys.executable, os.path.join(GATEWAY_DIR, "main.py")],
                                cwd=self.tmp.name, env=env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in proc.stderr], daemon=True).start()
        deadline = time.monotonic() + 15
        while True:
            line = lines.get(timeout=max(deadline - time.monotonic(), 0.1))
            found = re.search(r"http://127\.0\.0\.1:(\d+)", line)
            if found:
                port = int(found.group(1))
                break
        self.assert_empty(*request(port, "GET", "/"), 404)
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(timeout=10), 0)
        proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
