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
import server as shell  # noqa: E402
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


with open(os.path.join(REPO, "webui", "index.html"), "rb") as fh:
    PAGE = fh.read()
POOLS = {"foxy": {"label": "FoxyVPN", "path": "/p/foxy/"},
         "urn": {"label": "URnetwork", "path": "/p/urn/"}}
POOLS_JS = ("const POOLS = " + json.dumps(POOLS, ensure_ascii=False) + ";\n").encode()
# Carries both rewrite targets: only the page and pools.js may be touched.
POOL_PAGE = b'<html><script src="/pools.js"></script>{"path": "/p/x/"}\xff\xfe</html>'
# What the shell may not send back: outside its allowlist, or the gateway's own Cache-Control.
PASSED_HEADERS = (("ETag", '"abc"'), ("Last-Modified", "Wed, 21 Oct 2015 07:28:00 GMT"),
                  ("Expires", "Thu, 01 Dec 1994 16:00:00 GMT"))
DROPPED_HEADERS = (("Set-Cookie", "sid=1"), ("Server", "stub"), ("X-Extra", "1"),
                   ("Cache-Control", "max-age=99"))
# Fixed answers by request target; anything else is echoed as {}.
ROUTES = {
    "/": (200, PAGE, "text/html; charset=utf-8", ()),
    "/?unavailable": (500, PAGE, "text/html; charset=utf-8", ()),
    "/pools.js": (200, POOLS_JS, "application/javascript; charset=utf-8", ()),
    "/pools.js?as-text": (200, POOLS_JS, "text/plain", ()),
    "/p/urn/": (200, POOL_PAGE, "text/html; charset=utf-8", ()),
    "/p/urn/redirect": (302, b"", "text/plain", (("Location", "/p/urn/landed"),)),
    "/p/urn/cross": (302, b"", "text/plain", (("Location", "http://other.example/x"),)),
    "/p/urn/protocol-cross": (302, b"", "text/plain", (("Location", "//other.example/x"),)),
    "/p/urn/headers": (200, b"{}", "application/json", PASSED_HEADERS + DROPPED_HEADERS),
}


class EchoHandler(BaseHTTPRequestHandler):
    """Stands in for the shell: records what reaches it, answers the fixed routes, echoes the rest."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def _echo(self):
        length = int(self.headers.get("Content-Length") or 0)
        EchoHandler.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(length)))
        if self.path in ROUTES:
            status, body, ctype, extra = ROUTES[self.path]
        elif self.path == "/p/urn/hang":
            # Never answers: the gateway's wait for the shell must end on its own.
            time.sleep(1)
            return
        else:
            status, body, ctype, extra = 200, b"{}", "application/json", ()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for name, value in extra:
            self.send_header(name, value)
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


def request(port, method, target, auth=None, headers=None, body=None):
    hdrs = dict(headers or {})
    if auth is not None:
        hdrs["Authorization"] = "Basic " + base64.b64encode(auth).decode()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, target, body=body, headers=hdrs)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def raw_request(port, raw):
    """Send bytes as one request; return what the server sends before it closes."""
    sock = connect(port)
    try:
        sock.sendall(raw)
        return read_close(sock)
    finally:
        sock.close()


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
        cls.netloc = "127.0.0.1:%d" % cls.echo.server_address[1]
        cls.gw = Gateway(make_config(shell_url="http://" + cls.netloc))

    @classmethod
    def tearDownClass(cls):
        cls.gw.close()
        cls.echo.shutdown()
        cls.echo.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        EchoHandler.seen.clear()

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

    def under(self, path):
        """A path of the shell, under the test prefix."""
        return "/" + PREFIX + path

    def get(self, path, **kwargs):
        kwargs.setdefault("auth", CREDENTIAL)
        return request(self.gw.port, "GET", self.under(path), **kwargs)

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
        self.assertEqual((status, body), (200, b"{}"))
        self.assertNotIn("WWW-Authenticate", headers)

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

    def test_forwarded_request_reaches_shell_without_prefix(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = self.get("/p/urn/ui-state?q=1")
        self.assertEqual((status, body), (200, b"{}"))
        method, path, hdrs, body = EchoHandler.seen[-1]
        self.assertEqual((method, path), ("GET", "/p/urn/ui-state?q=1"))
        self.assertEqual(hdrs["Host"], self.netloc)
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=request method=GET route=proxy status=200 "
                         r"dur=\d+\.\d{3} path=/p/urn/ui-state\n\Z")

    def test_bare_prefix_redirects_to_its_directory_form(self):
        status, headers, body = request(self.gw.port, "GET", "/" + PREFIX, auth=CREDENTIAL)
        self.assert_empty(status, headers, body, 301)
        self.assertEqual(headers.get("Location"), self.under("/"))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertEqual(EchoHandler.seen, [])

    def test_shell_never_sees_authorization_or_cookie(self):
        for method in ["GET", "POST"]:
            with self.subTest(method):
                status, headers, body = request(self.gw.port, method, self.under("/p/urn/register"),
                                                auth=CREDENTIAL, headers={"Cookie": "sid=1"},
                                                body=b"{}" if method == "POST" else None)
                self.assertEqual(status, 200)
                for name in ["Authorization", "Cookie"]:
                    self.assertNotIn(name, EchoHandler.seen[-1][2])

    def test_forwarded_headers_are_the_shell_allowlists(self):
        sent = {"Accept": "application/json", "Accept-Language": "zh-Hant", "Content-Type": "text/plain",
                "Cache-Control": "no-cache", "If-None-Match": '"abc"',
                "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT", "Accept-Encoding": "gzip",
                "User-Agent": "agent/1", "Referer": "http://example.com/", "Origin": "http://example.com",
                "Authorization": self.basic(USER, PASSWORD), "Cookie": "sid=1"}
        # Request side: what the shell allows, plus the Host its allowlist checks.
        status, headers, body = self.get("/p/urn/ui-state", headers=sent)
        self.assertEqual((status, body), (200, b"{}"))
        self.assertEqual(set(EchoHandler.seen[-1][2]),
                         (shell.FORWARD_REQ_HEADERS - {"Content-Length"}) | {"Host"})
        # Response side: what the shell allows, plus the gateway's own safe headers.
        status, headers, body = self.get("/p/urn/headers")
        self.assertEqual((status, body), (200, b"{}"))
        self.assertEqual(headers.get("Content-Type"), "application/json")
        self.assertEqual(headers.get("Content-Length"), "2")
        for name, value in PASSED_HEADERS:
            self.assertEqual(headers.get(name), value)
        self.assertEqual(headers.get_all("Cache-Control"), ["no-store"])
        self.assertEqual(set(headers.keys()) - {"Date"}, shell.FORWARD_RESP_HEADERS | set(SAFE_HEADERS))

    def test_same_origin_location_returns_under_prefix_and_cross_origin_is_dropped(self):
        status, headers, body = self.get("/p/urn/redirect")
        self.assertEqual(status, 302)
        self.assertEqual(headers.get("Location"), self.under("/p/urn/landed"))
        for path in ["/p/urn/cross", "/p/urn/protocol-cross"]:
            with self.subTest(path):
                status, headers, body = self.get(path)
                self.assertEqual(status, 302)
                self.assertIsNone(headers.get("Location"))

    def test_page_and_pools_js_are_rewritten_and_other_bodies_pass_through(self):
        status, headers, body = self.get("/")
        self.assertEqual((status, headers.get("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertEqual(body, PAGE.replace(b'src="/pools.js"', b'src="/%s/pools.js"' % PREFIX.encode()))
        self.assertEqual(headers.get("Content-Length"), str(len(body)))
        status, headers, body = self.get("/pools.js")
        self.assertEqual((status, headers.get("Content-Type")),
                         (200, "application/javascript; charset=utf-8"))
        self.assertEqual(body, POOLS_JS.replace(b'"/p/', b'"/%s/p/' % PREFIX.encode()))
        self.assertEqual(headers.get("Content-Length"), str(len(body)))
        # POOL_PAGE carries both rewrite targets and still comes back byte for byte.
        status, headers, body = self.get("/p/urn/")
        self.assertEqual((status, body), (200, POOL_PAGE))

    def test_rewrite_needs_a_200_with_a_page_type(self):
        status, headers, body = self.get("/?unavailable")
        self.assertEqual((status, body), (500, PAGE))
        status, headers, body = self.get("/pools.js?as-text")
        self.assertEqual((status, headers.get("Content-Type"), body), (200, "text/plain", POOLS_JS))

    def test_post_body_reaches_shell_unchanged(self):
        sent = bytes(range(256)) * 4
        status, headers, body = request(self.gw.port, "POST", self.under("/p/urn/register?uid=a"),
                                        auth=CREDENTIAL, body=sent,
                                        headers={"Content-Type": "application/octet-stream"})
        self.assertEqual((status, body), (200, b"{}"))
        method, path, hdrs, received = EchoHandler.seen[-1]
        self.assertEqual((method, path, received), ("POST", "/p/urn/register?uid=a", sent))
        self.assertEqual(hdrs["Content-Length"], str(len(sent)))
        self.assertEqual(hdrs["Content-Type"], "application/octet-stream")

    def test_chunked_or_ambiguous_length_gets_400_without_forwarding(self):
        head = "POST %s HTTP/1.1\r\nHost: x\r\nAuthorization: %s\r\n" % (
            self.under("/p/urn/register"), self.basic(USER, PASSWORD))
        for label, rest in [("chunked", "Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n"),
                            ("two lengths", "Content-Length: 3\r\nContent-Length: 4\r\n\r\nabc")]:
            with self.subTest(label):
                data = raw_request(self.gw.port, (head + rest).encode())
                self.assertTrue(data.startswith(b"HTTP/1.1 400 "), data[:64])
                self.assertTrue(data.endswith(b"\r\n\r\n"))
        self.assertEqual(EchoHandler.seen, [])

    def test_oversized_body_refused_before_forwarding(self):
        status, headers, body = request(self.gw.port, "POST", self.under("/p/urn/register"),
                                        auth=CREDENTIAL, headers={"Content-Length": "1025"})
        self.assert_empty(status, headers, body, 413)
        self.assertEqual(EchoHandler.seen, [])

    def test_shell_down_yields_502_with_one_log_line(self):
        gw = self.start_gateway()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assert_empty(*request(gw.port, "GET", self.under("/p/urn/status"), auth=CREDENTIAL), 502)
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=request method=GET route=proxy status=502 "
                         r"dur=\d+\.\d{3} path=/p/urn/status\n\Z")
        # A shell that never answers is down the same way once its timeout passes.
        with mock.patch.object(server, "SHELL_TIMEOUT", 0.3):
            started = time.monotonic()
            status, headers, body = self.get("/p/urn/hang")
        self.assert_empty(status, headers, body, 502)
        self.assertLess(time.monotonic() - started, 1)

    def test_connection_cap_closes_extra_connection_without_thread(self):
        gw = self.start_gateway(http_max_connections=2, header_timeout=30)
        held = [connect(gw.port) for _ in range(2)]
        for s in held:
            self.addCleanup(s.close)
        wait_until(lambda: gw.http.live == 2)
        # A connection counts as live at accept, before its thread runs: wait for both threads.
        wait_until(lambda: None not in {t.ident for t in threading.enumerate()})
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
                                        headers={"Content-Length": "8"}, body=b"12345678")
        self.assert_empty(status, headers, body, 502)
        self.assertEqual(headers.get("Connection"), "close")
        status, headers, body = request(gw.port, "POST", target, auth=CREDENTIAL,
                                        headers={"Content-Length": "eight"})
        self.assert_empty(status, headers, body, 400)
        status, headers, body = request(gw.port, "POST", target,
                                        headers={"Content-Length": "9"})
        self.assert_empty(status, headers, body, 401)

    def test_log_holds_no_secret_or_request_line(self):
        # The shell is down: what passes the gate ends in the gateway's own 502.
        gw = self.start_gateway()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assert_empty(*request(gw.port, "GET", "/nope"), 404)
            self.assert_empty(*request(gw.port, "GET", "/" + PREFIX), 401)
            self.assert_empty(*request(gw.port, "GET", "/" + PREFIX + "/p/urn/status",
                                       headers={"Authorization": self.basic(USER, "nope")}), 401)
            self.assert_empty(*request(gw.port, "HEAD", "/" + PREFIX + "/p/urn/status?uid=a",
                                       auth=CREDENTIAL), 502)
            self.assert_empty(*request(gw.port, "PUT", "/" + PREFIX + "/p/urn/x?y=2",
                                       auth=CREDENTIAL), 502)
            self.assert_empty(*request(gw.port, "POST", "/" + PREFIX + "/p/urn/register",
                                       auth=CREDENTIAL, headers={"Content-Length": "1025"}), 413)
            self.assert_empty(*request(gw.port, "FROB", "/"), 501)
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
            # server is the shell, first-party: the gateway forwards its header allowlists.
            self.assertFalse(imported - sys.stdlib_module_names - {"server"}, "%s: %s" % (name, imported))

    def test_no_response_names_the_server(self):
        for method, target, headers in [("GET", "/", None), ("GET", "/" + PREFIX, None)]:
            status, hdrs, body = request(self.gw.port, method, target, headers=headers)
            self.assertNotIn("Server", hdrs)
            self.assertEqual(body, b"")
        # The shell's own Server header does not come back through the gateway.
        status, hdrs, body = request(self.gw.port, "GET", "/" + PREFIX + "/x",
                                     headers={"Authorization": self.basic(USER, PASSWORD)})
        self.assertNotIn("Server", hdrs)
        self.assertEqual(body, b"{}")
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
