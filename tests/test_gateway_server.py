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
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server as shell  # noqa: E402
from gateway import ageenc, config, main, mihomo, profile, server  # noqa: E402
import age_testkit  # noqa: E402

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
    r"route=(?:sub|vpngate|proxy|relay|rejected) status=\d+ dur=\d+\.\d{3}(?: path=\S+)?$")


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
    # Pool inventories by status path: a (status, body) pair, or "hang" to never answer.
    statuses = {}

    def log_message(self, *a):
        pass

    def _echo(self):
        length = int(self.headers.get("Content-Length") or 0)
        EchoHandler.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(length)))
        if self.path in EchoHandler.statuses:
            self._status(EchoHandler.statuses[self.path])
            return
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

    def _status(self, answer):
        """One pool's /status: a (status, body) pair, or "hang", which never answers
        and leaves the read to end at the reader's own timeout."""
        if answer == "hang":
            time.sleep(1)
            return
        status, body = answer
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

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


def found(pool, uid, port, ptype="socks5"):
    """One instance as the profile builder normalises it."""
    return {"pool": pool, "uid": uid, "type": ptype, "host": "127.0.0.1", "port": port}


def answer(pool, *uids):
    """Make the stub shell list uids on a pool, on local ports 20001 up, at its real status path."""
    entries = [(uid, 20001 + index) for index, uid in enumerate(uids)]
    if pool == "ws":
        body = {"nodes": [{"uid": uid, "socks": "socks5://127.0.0.1:%d" % port} for uid, port in entries]}
    elif pool == "vg":
        body = {"clients": {uid: {"port": port} for uid, port in entries}}
    else:
        body = {"instances": [{"uid": uid, "proxy": "socks5://127.0.0.1:%d" % port} for uid, port in entries]}
    EchoHandler.statuses[profile.POOLS[pool].status] = (200, body)


def hold_ports(count):
    """Bind count consecutive loopback ports and keep them, so a test can hand the range to the manager."""
    while True:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        base = probe.getsockname()[1]
        probe.close()
        held = []
        try:
            for port in range(base, base + count):
                sock = socket.socket()
                held.append(sock)
                sock.bind(("127.0.0.1", port))
            return held
        except OSError:
            for sock in held:
                sock.close()


def listen(port):
    """One stub VLESS listener: answers whatever arrives with a status, then closes."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(16)

    def serve():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(2)
                    conn.recv(65536)
                    conn.sendall(b"HTTP/1.1 400 X\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    return sock


class ControllerHandler(BaseHTTPRequestHandler):
    """The controller's reload route; the server behind it decides what a reload does."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_PUT(self):
        srv = self.server
        length = int(self.headers.get("Content-Length") or 0)
        listeners = json.loads(json.loads(self.rfile.read(length))["payload"])["listeners"]
        if srv.put_status == 204:
            srv.apply(listeners)
        self.send_response(srv.put_status)
        self.send_header("Content-Length", "0")
        self.end_headers()


class StubController(ThreadingHTTPServer):
    """Stands in for mihomo's controller: a reload it accepts binds the listeners
    of the config it was handed; any other status refuses it."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ControllerHandler)
        self.put_status = 204
        self.sockets = {}

    def apply(self, listeners):
        wanted = {listener["port"] for listener in listeners}
        for port, sock in list(self.sockets.items()):
            if port not in wanted:
                del self.sockets[port]
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()
        for port in wanted:
            if port not in self.sockets:
                self.sockets[port] = listen(port)

    def reset(self):
        for sock in self.sockets.values():
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        self.sockets.clear()
        self.put_status = 204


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

    def test_client_that_left_is_one_log_line(self):
        log = io.StringIO()
        # The answer finds the client gone, as it does for a scanner that hangs up.
        with mock.patch.object(server.Handler, "do_GET", side_effect=BrokenPipeError), \
                contextlib.redirect_stderr(log):
            self.assertEqual(raw_request(self.gw.port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"), b"")
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=client_left pool=None uid=None\n\Z")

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

    def test_request_line_the_stdlib_splits_on_a_nbsp_still_gets_404(self):
        # str.split treats \xa0 as a separator and bytes.split does not: the gate answers anyway.
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            answer = raw_request(self.gw.port, b"GET\xa0/\xa0HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertTrue(answer.startswith(b"HTTP/1.1 404 "), answer[:40])
        self.assertTrue(answer.endswith(b"\r\n\r\n"))
        self.assertRegex(log.getvalue(), r"method=GET route=rejected status=404 dur=\d+\.\d{3}\n\Z")
        self.assertEqual(EchoHandler.seen, [])

    def test_unknown_method_token_reaches_neither_log_nor_status_line(self):
        for label, token in [("flood", b"A" * 60000), ("control byte", b"GET\x01")]:
            with self.subTest(label):
                log = io.StringIO()
                with contextlib.redirect_stderr(log):
                    answer = raw_request(self.gw.port, token + b" / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                self.assertTrue(answer.startswith(b"HTTP/1.1 501 "), answer[:40])
                self.assertLess(len(answer), 400)
                self.assertNotIn(token[:16], answer)
                self.assertRegex(log.getvalue(), r"\Appc gateway \S+Z event=request method=- route=rejected status=501 "
                                   r"dur=\d+\.\d{3}\n\Z")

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
            "controller inside the listener range": dict(make_config(), controller_port=40000),
            "not an age1 recipient": dict(make_config(), age_recipient="age1" + "Q" * 58),
            "unknown pool": dict(make_config(), pools=["foxy", "adguard"]),
            "repeated pool": dict(make_config(), pools=["urn", "urn"]),
            "no pools": dict(make_config(), pools=[]),
            "pools not a list": dict(make_config(), pools="urn"),
            "unhashable pool": dict(make_config(), pools=[["urn"]]),
            "non-string pool": dict(make_config(), pools=[True]),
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
        self.assertEqual(set(example),
                         set(config.KEYS) | set(config.OPTIONAL_KEYS) | {"_about"})
        self.assertEqual(example["idle_timeout"], 900)

    def test_optional_gateway_keys_default(self):
        cfg = make_config()
        for key in config.OPTIONAL_KEYS:
            del cfg[key]
        cfg = config.validate(cfg)
        self.assertEqual(cfg["vpngate_nodes"],
                         "/var/lib/vpngate-hub/publish/hub-nodes.json")
        self.assertEqual(cfg["vpngate_ovpn_template"],
                         "shared-mihomo/mihomo/ovpn-template.json")
        cfg = make_config(vpngate_nodes="some/relative.json")
        self.assertEqual(cfg["vpngate_nodes"], "some/relative.json")

    def test_served_pools_default_to_every_pool_and_may_name_a_subset(self):
        self.assertEqual(make_config()["pools"], ["foxy", "urn", "ws", "vg"])
        self.assertEqual(make_config(pools=["urn"])["pools"], ["urn"])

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


SUB = "/" + PREFIX + "/sub"
STATUS_PATHS = [profile.POOLS[pool].status for pool in profile.POOLS]


class SubscriptionTest(unittest.TestCase):
    """The subscription route on a real mihomo manager, with a stub controller and
    stub listeners; the stub shell serves the pools' statuses at their real paths."""

    @classmethod
    def setUpClass(cls):
        cls.echo = start_echo()
        cls.ctrl = StubController()
        threading.Thread(target=cls.ctrl.serve_forever, daemon=True).start()
        cls.pinned, _ = age_testkit.known_answer()
        cls.identity = ageenc.bech32_decode(cls.pinned["identity"])[1]

    @classmethod
    def tearDownClass(cls):
        cls.ctrl.reset()
        for srv in (cls.echo, cls.ctrl):
            srv.shutdown()
            srv.server_close()

    def setUp(self):
        EchoHandler.seen.clear()
        EchoHandler.statuses = {}
        self.ctrl.reset()
        self.tmp = tempfile.TemporaryDirectory(prefix="ppc-gateway-sub-")
        self.addCleanup(self.tmp.cleanup)
        # The listener range is held until the stub controller is about to bind it.
        self.held = hold_ports(4)
        self.addCleanup(self.release_ports)
        base = self.held[0].getsockname()[1]
        self.cfg = make_config(shell_url="http://127.0.0.1:%d" % self.echo.server_address[1],
                               age_recipient=self.pinned["recipient"], mihomo_bin="",
                               state_dir=os.path.join(self.tmp.name, "state"),
                               controller_port=self.ctrl.server_address[1],
                               listener_port_base=base, listener_port_max=base + 3)
        self.mgr = mihomo.Mihomo(self.cfg)
        self.addCleanup(self.mgr.close)
        self.port = self.start_gateway(self.cfg, self.mgr).server_address[1]

    def release_ports(self):
        for sock in self.held:
            sock.close()
        self.held = []

    def start_gateway(self, cfg, manager):
        """An HTTP port from the server's constructor, serving until the test ends."""
        http = server.GatewayServer(cfg["http_port"], cfg, manager)
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(http.shutdown)
        return http

    def opened(self, body):
        """The profile behind a subscription body."""
        return age_testkit.decrypt(body, self.identity).decode("utf-8")

    def quiet(self, *args, **kwargs):
        """A request to this gateway with the log captured: (status, headers, body)."""
        with contextlib.redirect_stderr(io.StringIO()):
            return request(self.port, *args, **kwargs)

    def listed(self, **kwargs):
        """The node names of the profile the subscription answers with."""
        built = json.loads(self.opened(self.quiet("GET", SUB, **kwargs)[2]))
        return [node["name"] for node in built["proxies"]]

    def assert_refused(self, cause, port=None):
        """Fetch once: an empty 502 with no challenge, and one request line that
        names cause and carries no secret. Returns the seconds the fetch took."""
        log = io.StringIO()
        started = time.monotonic()
        with contextlib.redirect_stderr(log):
            status, headers, body = request(port or self.port, "GET", SUB)
        elapsed = time.monotonic() - started
        self.assertEqual((status, body), (502, b""))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertNotIn("Server", headers)
        for name, value in SAFE_HEADERS.items():
            self.assertEqual(headers.get(name), value)
        requests = [line for line in log.getvalue().splitlines() if " route=sub " in line]
        self.assertEqual(len(requests), 1, log.getvalue())
        self.assertRegex(requests[0], r"\Appc gateway \S+Z event=%s method=GET route=sub "
                                     r"status=502 dur=\d+\.\d{3}\Z" % cause)
        for secret in [PREFIX, PASSWORD, "Authorization"]:
            self.assertNotIn(secret, log.getvalue())
        return elapsed

    def test_subscription_is_armored_and_decrypts_to_the_applied_inventory(self):
        answer("foxy", "a", "b")
        answer("urn", "c")
        answer("ws")
        answer("vg", "d")
        self.release_ports()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = request(self.port, "GET", SUB)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/plain; charset=utf-8")
        self.assertEqual(headers.get("Content-Length"), str(len(body)))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertTrue(body.startswith(age_testkit.BEGIN), body[:40])
        self.assertTrue(body.endswith(age_testkit.END + b"\n"))
        # ws reported no instance: it gets no node and no group.
        inventory = {"foxy": [found("foxy", "a", 20001), found("foxy", "b", 20002)],
                     "urn": [found("urn", "c", 20001)], "vg": [found("vg", "d", 20001, "http")]}
        self.assertEqual(self.opened(body), profile.build_profile_from(inventory, self.cfg))
        self.assertEqual(sorted(self.mgr.listeners), ["foxy/a", "foxy/b", "urn/c", "vg/d"])
        # The fetch read every pool's status through the shell and asked for nothing else.
        self.assertEqual(sorted(seen[1] for seen in EchoHandler.seen), sorted(STATUS_PATHS))
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=request method=GET route=sub status=200 "
                         r"dur=\d+\.\d{3}\n\Z")

    def test_subscription_needs_no_credential_and_sends_none_to_the_shell(self):
        answer("foxy", "a")
        self.release_ports()
        expected = profile.build_profile_from({"foxy": [found("foxy", "a", 20001)]}, self.cfg)
        cases = [("no credential", {}),
                 ("wrong password", {"auth": USER.encode() + b":nope"}),
                 ("wrong scheme", {"headers": {"Authorization": "Bearer nobody"}}),
                 ("right credential", {"auth": CREDENTIAL})]
        for label, kwargs in cases:
            with self.subTest(label):
                EchoHandler.seen.clear()
                status, headers, body = self.quiet("GET", SUB, **kwargs)
                self.assertEqual((status, headers.get("Content-Type")),
                                 (200, "text/plain; charset=utf-8"))
                self.assertNotIn("WWW-Authenticate", headers)
                self.assertEqual(self.opened(body), expected)
                # The shell was asked for the statuses alone, and no credential came with them.
                self.assertEqual([seen[1] for seen in EchoHandler.seen], STATUS_PATHS)
                self.assertFalse(any("Authorization" in seen[2] for seen in EchoHandler.seen))

    def test_only_the_exact_sub_path_is_the_subscription(self):
        answer("foxy", "a")
        self.release_ports()
        # A query leaves the path what it is.
        status, headers, body = self.quiet("GET", SUB + "?refresh=1")
        self.assertEqual(status, 200)
        self.assertTrue(body.startswith(age_testkit.BEGIN))
        # The directory form and anything deeper meet the credential gate like any other path.
        for target in [SUB + "/", SUB + "/later"]:
            with self.subTest(target):
                EchoHandler.seen.clear()
                status, headers, body = self.quiet("GET", target)
                self.assertEqual((status, body), (401, b""))
                self.assertEqual(headers.get("WWW-Authenticate"), CHALLENGE)
                self.assertEqual(EchoHandler.seen, [])
        # So does the path itself under any method but GET; with the credential
        # each of them is carried to the shell with the prefix removed.
        for method, target in [("GET", SUB + "/"), ("HEAD", SUB), ("POST", SUB), ("PUT", SUB)]:
            with self.subTest(method=method, target=target):
                EchoHandler.seen.clear()
                status, headers, body = self.quiet(method, target, auth=CREDENTIAL, body=b"")
                self.assertEqual(status, 200)
                self.assertNotIn("WWW-Authenticate", headers)
                self.assertEqual([(seen[0], seen[1]) for seen in EchoHandler.seen],
                                 [(method, target[len(PREFIX) + 1:])])

    def test_subscription_answer_closes_the_connection_over_an_unread_body(self):
        answer("foxy", "a")
        self.release_ports()
        status, headers, body = self.quiet("GET", SUB, body=b"x")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Connection"), "close")

    def test_instance_added_or_deleted_is_listed_by_the_next_fetch(self):
        answer("foxy", "a")
        answer("urn", "b")
        self.release_ports()
        self.assertEqual(self.listed(), ["foxyvpn-a", "urn-b"])
        answer("urn", "b", "c")
        self.assertEqual(self.listed(), ["foxyvpn-a", "urn-b", "urn-c"])
        answer("urn", "c")
        self.assertEqual(self.listed(), ["foxyvpn-a", "urn-c"])

    def test_unreadable_pool_status_yields_502_and_no_profile(self):
        answer("foxy", "a")
        EchoHandler.statuses[profile.POOLS["urn"].status] = (500, {"error": "down"})
        self.assert_refused("inventory_unapplied")
        # A status that never answers ends at the status read's own timeout.
        EchoHandler.statuses[profile.POOLS["urn"].status] = "hang"
        with mock.patch.object(profile, "SHELL_TIMEOUT", 0.3):
            elapsed = self.assert_refused("inventory_unapplied")
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 2)

    def test_unreachable_shell_yields_502_and_no_profile(self):
        cfg = dict(self.cfg, shell_url="http://127.0.0.1:1")
        manager = mihomo.Mihomo(cfg)
        self.addCleanup(manager.close)
        port = self.start_gateway(cfg, manager).server_address[1]
        self.assert_refused("inventory_unapplied", port)

    def test_refused_reload_yields_502_until_the_controller_applies(self):
        answer("foxy", "a")
        self.release_ports()
        self.assertEqual(self.listed(), ["foxyvpn-a"])
        self.ctrl.put_status = 500
        answer("foxy", "a", "b")
        self.assert_refused("inventory_unapplied")
        # The controller accepts again: the next fetch lists the new instance.
        self.ctrl.put_status = 204
        self.assertEqual(self.listed(), ["foxyvpn-a", "foxyvpn-b"])

    def test_emptied_pool_holding_its_listeners_yields_502(self):
        answer("foxy", "a")
        answer("urn", "b")
        self.release_ports()
        self.assertEqual(self.listed(), ["foxyvpn-a", "urn-b"])
        answer("foxy")
        self.assert_refused("inventory_unapplied")
        self.assertEqual(sorted(self.mgr.listeners), ["foxy/a", "urn/b"])
        # The instance is back: the next fetch lists it again.
        answer("foxy", "a")
        self.assertEqual(self.listed(), ["foxyvpn-a", "urn-b"])

    def test_no_manager_or_a_failing_reconcile_yields_502(self):
        port = self.start_gateway(self.cfg, None).server_address[1]
        self.assert_refused("no_manager", port)
        # What the reconcile raises is named by its type alone.
        with mock.patch.object(self.mgr, "reconcile", side_effect=RuntimeError(PASSWORD)):
            self.assert_refused("reconcile_error_RuntimeError")


class VPNGateRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pinned, _ = age_testkit.known_answer()
        cls.identity = ageenc.bech32_decode(cls.pinned["identity"])[1]
        cls.tmp = tempfile.TemporaryDirectory(prefix="ppc-gateway-vpngate-")
        cls.nodes = os.path.join(cls.tmp.name, "hub-nodes.json")
        cls.tpl = os.path.join(cls.tmp.name, "tpl.json")
        with open(cls.nodes, "w", encoding="utf-8") as fh:
            json.dump({"nodes": [
                {"ip": "1.1.1.1", "p": 443, "k": "u", "cc": "JP",
                 "r": 10, "sc": 90, "pi": 5, "sp": 30.0},
                {"ip": "2.2.2.2", "p": 1194, "k": "t", "cc": "US",
                 "r": 20, "sc": 80, "pi": 9, "sp": 10.0},
            ]}, fh)
        with open(cls.tpl, "w", encoding="utf-8") as fh:
            json.dump({"cipher": "AES-128-CBC", "auth": "SHA1", "mtu": 1100,
                       "ping": 10, "ca": "CA_PEM", "cert": "CERT_PEM",
                       "key": "KEY_PEM"}, fh)
        cls.echo = start_echo()
        cls.gw = Gateway(make_config(
            shell_url="http://127.0.0.1:%d" % cls.echo.server_address[1],
            age_recipient=cls.pinned["recipient"],
            vpngate_nodes=cls.nodes, vpngate_ovpn_template=cls.tpl))

    @classmethod
    def tearDownClass(cls):
        cls.gw.close()
        cls.echo.shutdown()
        cls.echo.server_close()
        cls.tmp.cleanup()

    def url(self, rest):
        return "/" + PREFIX + rest

    def decrypt(self, body):
        return age_testkit.decrypt(body, self.identity).decode("utf-8")

    def test_document_without_credential(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = request(self.gw.port, "GET",
                                            self.url("/vpngate?cc=JP&n=5"))
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "text/yaml; charset=utf-8")
        self.assertNotIn("WWW-Authenticate", headers)
        text = self.decrypt(body)
        self.assertIn("proxy-groups:", text)
        self.assertIn("VG-JP-1.1.1.1", text)
        self.assertNotIn("VG-US-2.2.2.2", text)
        lines = log.getvalue().splitlines()
        self.assertEqual(len(lines), 1, log.getvalue())
        self.assertRegex(lines[0], r"event=request method=GET route=vpngate status=200 ")
        for secret in (PREFIX, "cc=JP", "n=5", PASSWORD, "Authorization"):
            self.assertNotIn(secret, log.getvalue())

    def test_empty_filter_is_502(self):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = request(self.gw.port, "GET",
                                            self.url("/vpngate?cc=ZZ"))
        self.assertEqual((status, body), (502, b""))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertRegex(log.getvalue(),
                         r"event=empty_filter method=GET route=vpngate status=502 ")

    def test_missing_publish_file_is_503(self):
        gw = Gateway(make_config(
            shell_url="http://127.0.0.1:%d" % self.echo.server_address[1],
            age_recipient=self.pinned["recipient"],
            vpngate_nodes="/nonexistent/hub-nodes.json",
            vpngate_ovpn_template=self.tpl))
        self.addCleanup(gw.close)
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = request(gw.port, "GET", self.url("/vpngate"))
        self.assertEqual((status, body), (503, b""))
        self.assertNotIn("WWW-Authenticate", headers)
        self.assertRegex(log.getvalue(),
                         r"event=publish_unavailable method=GET route=vpngate status=503 ")

    def test_only_the_exact_path_is_credential_free(self):
        for target, method in (("/vpngate/", "GET"), ("/vpngate/x", "GET"),
                               ("/vpngate", "POST")):
            with self.subTest(target=target, method=method):
                status, headers, _ = request(self.gw.port, method, self.url(target))
                self.assertEqual(status, 401)
                self.assertIn("WWW-Authenticate", headers)


if __name__ == "__main__":
    unittest.main()
