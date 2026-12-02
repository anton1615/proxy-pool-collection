"""The gateway as one system, started by its entry point from a temp config.

Nothing is mocked and nothing is patched. A gateway process runs main.py on a
temp config against a stub shell that carries /p/<pool>/ paths to four stub
pools the way the shell does, a stub controller that takes the reloads, and
stub VLESS listeners on consecutive loopback ports the manager hands out. The
stubs run in this process, so what reached each of them is read from its own
record: the reloads the controller took, the calls each pool was asked, the
heads each listener heard.
"""
import base64
import http.client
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
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import age_testkit  # noqa: E402
from gateway import ageenc, config, profile  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(REPO, "webui", "gateway", "main.py")
PREFIX = "abcdef12-3456-789a-bcde-f01234567890"
USER, PASSWORD = "owner", "correct horse battery"
CREDENTIAL = USER.encode() + b":" + PASSWORD.encode()
CHALLENGE = 'Basic realm="ppc", charset="UTF-8"'
SUB = "/" + PREFIX + "/sub"
# The shell's status paths of the pools, vg's api shape included.
STATUS_PATHS = [record.status for record in profile.POOLS.values()]
# Consecutive loopback ports: one stub listener on each, the range the gateway hands out.
LISTENER_PORTS = 9
# The instances each stub pool starts with. foxy holds two, so a delete leaves one behind.
START = {"foxy": ("alpha", "beta"), "urn": ("gamma",), "ws": ("delta",), "vg": ("epsilon",)}
LABELS = {"foxy": "FoxyVPN", "urn": "URnetwork", "ws": "Windscribe", "vg": "VPNGate"}
PAGE = b'<!doctype html><html><head><script src="/pools.js"></script></head><body>shell</body></html>\n'
POOLS_JS = ("const POOLS = " + json.dumps(
    {pool: {"label": LABELS[pool], "path": "/p/%s/" % pool} for pool in profile.POOLS},
    ensure_ascii=False) + ";\n").encode()
# A WebSocket upgrade whose method and target are filled in per request.
UPGRADE = ("GET %s HTTP/1.1\r\n"
           "Host: gateway.test\r\n"
           "Connection: Upgrade\r\n"
           "Upgrade: websocket\r\n"
           "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
           "Sec-WebSocket-Version: 13\r\n\r\n")
SWITCHING = (b"HTTP/1.1 101 Switching Protocols\r\n"
             b"Upgrade: websocket\r\n"
             b"Connection: Upgrade\r\n"
             b"Sec-WebSocket-Accept: s3pPLMBiTxaQ9kYGzzhZRbK+xOo=\r\n\r\n")
# What the entry point prints once the first reconcile is applied and the relay listens.
ANNOUNCE = re.compile(r"^ppc gateway on http://127\.0\.0\.1:(\d+), relay 127\.0\.0\.1:(\d+)\n$")


def upgrade(path):
    """A WebSocket handshake for one node path, as bytes."""
    return (UPGRADE % path).encode()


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
        "mihomo_bin": "",
        "controller_port": 0,
        "listener_port_base": 10000,
        "listener_port_max": 10100,
        "http_max_connections": 32,
        "relay_max_connections": 64,
        "header_timeout": 5,
        "idle_timeout": 900,
        "max_body_bytes": 1024,
    }
    cfg.update(overrides)
    return config.validate(cfg)


def serve(servers, poll=0.02):
    """Answer on every server until stop() is called on it."""
    for srv in servers:
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": poll}, daemon=True).start()


def stop(servers):
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def connect(port):
    return socket.create_connection(("127.0.0.1", port), timeout=5)


def recv_exact(sock, length):
    """The next length bytes; a peer that closes earlier fails the test."""
    data = b""
    while len(data) < length:
        block = sock.recv(length - len(data))
        if not block:
            raise AssertionError("peer closed after %d of %d bytes" % (len(data), length))
        data += block
    return data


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


def answer(handler, status, body, ctype):
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def request_of(head):
    """(method, target, upgrade) of a head a stub listener heard."""
    lines = head.split(b"\r\n")
    method, target = lines[0].split()[:2]
    upgrade = any(line.lower().startswith(b"upgrade:") for line in lines[1:])
    return method.decode(), target.decode(), upgrade


class StubPool(ThreadingHTTPServer):
    """One pool behind the shell: its instances, and every call it was asked with its answer.

    While hold is set, a status read signals arrived and waits: a test can land a
    register between two of the gateway's reads. seen holds (method, path, query,
    status, body) per call.
    """

    def __init__(self, pool, *uids):
        super().__init__(("127.0.0.1", 0), PoolHandler)
        self.pool = pool
        self.lock = threading.Lock()
        self.instances = {}
        self.taken = 0
        self.seen = []
        self.hold = None
        self.arrived = threading.Event()
        for uid in uids:
            self.register(uid, "us")

    def _entry(self, uid):
        rec = self.instances[uid]
        if self.pool == "ws":
            return {"uid": uid, "port": rec["port"], "socks": "socks5://127.0.0.1:%d" % rec["port"]}
        if self.pool == "vg":
            return {"port": rec["port"], "country": rec["country"]}
        # foxy binds every address, urn loopback: both reach the pool host.
        host = "0.0.0.0" if self.pool == "foxy" else "127.0.0.1"
        return {"uid": uid, "port": rec["port"], "proxy": "socks5://%s:%d" % (host, rec["port"])}

    def status(self):
        """The pool's /status body: one whole listing, taken under the lock."""
        with self.lock:
            entries = {uid: self._entry(uid) for uid in self.instances}
        if self.pool == "ws":
            return {"nodes": list(entries.values())}
        if self.pool == "vg":
            return {"count": len(entries), "clients": entries}
        return {"instances": list(entries.values())}

    def register(self, uid, country):
        with self.lock:
            if uid not in self.instances:
                self.instances[uid] = {"port": 21001 + self.taken, "country": country}
                self.taken += 1
            return self._entry(uid)

    def delete(self, uid):
        with self.lock:
            return self.instances.pop(uid, None) is not None

    def instance(self, uid):
        """One instance as the profile builder normalises it."""
        ptype, host = {"foxy": ("socks5", "127.0.0.1"), "urn": ("socks5", "127.0.0.1"),
                       "ws": ("socks5", "127.0.0.1"), "vg": ("http", "127.0.0.1")}[self.pool]
        return {"pool": self.pool, "uid": uid, "type": ptype, "host": host,
                "port": self.instances[uid]["port"]}


class PoolHandler(BaseHTTPRequestHandler):
    """A pool's own API, on the paths the shell reaches it at."""
    protocol_version = "HTTP/1.1"
    # A keep-alive connection nobody closes must not hold a thread past the test.
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        pool = self.server
        url = urlsplit(self.path)
        one = {k: v[0] for k, v in parse_qs(url.query).items()}
        uid = one.get("uid", "")
        if url.path == "/status":
            if pool.hold is not None:
                pool.arrived.set()
                pool.hold.wait(10)
            code, payload = 200, pool.status()
        elif url.path == "/register":
            code, payload = (400, {"error": "uid is required"}) if not uid else (
                200, pool.register(uid, one.get("country", "us")))
        elif url.path == "/delete":
            deleted = bool(uid) and pool.delete(uid)
            code, payload = (200 if deleted else 404 if uid else 400), {"deleted": deleted}
        else:
            code, payload = 404, {"error": "not found"}
        raw = json.dumps(payload).encode()
        pool.seen.append((self.command, url.path, url.query, code, raw))
        answer(self, code, raw, "application/json")


class ShellHandler(BaseHTTPRequestHandler):
    """The shell's routes: the page, pools.js, and /p/<pool>/ carried to the pool
    with the query as it came."""
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            return answer(self, 200, PAGE, "text/html; charset=utf-8")
        if url.path == "/pools.js":
            return answer(self, 200, POOLS_JS, "application/javascript; charset=utf-8")
        parts = url.path.split("/", 3)
        if len(parts) < 4 or parts[1] != "p":
            return answer(self, 404, b"not found", "text/plain")
        pool = self.server.pools.get(parts[2])
        rest = parts[3]
        if pool is None:
            return answer(self, 404, b"unknown pool", "text/plain")
        if pool.pool == "vg" and rest.startswith("api/"):
            rest = rest[len("api/"):]
        conn = http.client.HTTPConnection(*pool.server_address, timeout=5)
        try:
            conn.request(self.command, "/" + rest + (("?" + url.query) if url.query else ""))
            resp = conn.getresponse()
            status, ctype, body = resp.status, resp.headers.get_content_type(), resp.read()
        finally:
            conn.close()
        answer(self, status, body, ctype)


class StubShell(ThreadingHTTPServer):
    def __init__(self, pools):
        super().__init__(("127.0.0.1", 0), ShellHandler)
        self.pools = pools


class ControllerHandler(BaseHTTPRequestHandler):
    """The controller's two routes: /version answers, a reload is taken and kept."""
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *args):
        pass

    def _answer(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self.server.asks.append((self.command, self.path))
        self._answer(200)

    def do_PUT(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length))["payload"]
        self.server.asks.append((self.command, self.path))
        self.server.reloads.append(payload)
        self._answer(204)


class StubController(ThreadingHTTPServer):
    """Stands in for mihomo's controller: asks holds every request it had, reloads the
    config text of each PUT /configs in order."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ControllerHandler)
        self.asks = []
        self.reloads = []

    def reload(self, index):
        """The listeners of one reload's config."""
        return json.loads(self.reloads[index])["listeners"]


class ListenerHandler(BaseHTTPRequestHandler):
    """One stub VLESS listener's connection. A plain GET is the manager's proof that
    the listener is bound; it is answered with a status. A WebSocket handshake is
    answered with 101 and what follows is echoed. The head heard is kept on the server."""
    timeout = 10

    def log_message(self, *args):
        pass

    def handle(self):
        try:
            self._handle()
        except OSError:
            # The relay's side ended, or nothing came for a while: the connection is over.
            pass

    def _handle(self):
        raw = b""
        while b"\r\n\r\n" not in raw:
            block = self.connection.recv(4096)
            if not block:
                return
            raw += block
        head, _, rest = raw.partition(b"\r\n\r\n")
        head += b"\r\n\r\n"
        self.server.heads.append(head)
        if not request_of(head)[2]:
            self.connection.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            return
        self.connection.sendall(SWITCHING)
        if rest:
            self.connection.sendall(rest)
        while True:
            data = self.connection.recv(4096)
            if not data:
                return
            self.connection.sendall(data)


def open_listeners(count):
    """count stub VLESS listeners on consecutive free loopback ports, lowest port first."""
    while True:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        base = probe.getsockname()[1]
        probe.close()
        servers = []
        try:
            for port in range(base, base + count):
                srv = ThreadingHTTPServer(("127.0.0.1", port), ListenerHandler)
                srv.heads = []
                servers.append(srv)
        except OSError:
            # Something holds a port of this range: try another.
            for srv in servers:
                srv.server_close()
            continue
        return servers


class Gateway:
    """The gateway as a process its entry point runs on a temp config."""

    def __init__(self, cfg, tmp):
        path = os.path.join(tmp, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
        # The gateway publishes its listeners through tailscale; a stub keeps the real one out of reach.
        tailscale = os.path.join(tmp, "tailscale")
        with open(tailscale, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\nexit 0\n")
        os.chmod(tailscale, 0o755)
        self.proc = subprocess.Popen([sys.executable, MAIN], cwd=tmp,
                                     env=dict(os.environ, PPC_GATEWAY_CONFIG=path,
                                              PATH=tmp + os.pathsep + os.environ.get("PATH", "")),
                                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.lines = []
        announced = queue.Queue()
        self.reader = threading.Thread(target=self._read, args=(announced,), daemon=True)
        self.reader.start()
        deadline = time.monotonic() + 15
        while True:
            try:
                self.http_port, self.relay_port = announced.get(timeout=0.1)
                return
            except queue.Empty:
                if self.proc.poll() is None and time.monotonic() < deadline:
                    continue
            self.proc.kill()
            self.proc.wait()
            raise AssertionError("gateway did not announce its ports:\n" + "".join(self.lines))

    def _read(self, announced):
        for line in self.proc.stderr:
            self.lines.append(line)
            found = ANNOUNCE.match(line)
            if found:
                announced.put((int(found[1]), int(found[2])))

    def stop(self):
        """SIGTERM, the way systemctl stop ends it: the exit status, or None when it already ended."""
        if self.proc.poll() is not None:
            return None
        self.proc.send_signal(signal.SIGTERM)
        code = self.proc.wait(timeout=10)
        self.reader.join(5)
        self.proc.stderr.close()
        return code


class GatewayCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pinned, _ = age_testkit.known_answer()
        cls.identity = ageenc.bech32_decode(cls.pinned["identity"])[1]

    def make_shell(self, pools):
        raise NotImplementedError

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ppc-gateway-system-")
        self.addCleanup(tmp.cleanup)
        self.listeners = open_listeners(LISTENER_PORTS)
        self.base = self.listeners[0].server_address[1]
        self.pools = {pool: StubPool(pool, *uids) for pool, uids in START.items()}
        self.shell = self.make_shell(self.pools)
        self.ctrl = StubController()
        self.stubs = self.listeners + list(self.pools.values()) + [self.shell, self.ctrl]
        serve(self.stubs)
        self.addCleanup(stop, self.stubs)
        self.cfg = make_config(shell_url="http://127.0.0.1:%d" % self.shell.server_address[1],
                               age_recipient=self.pinned["recipient"], mihomo_bin="",
                               state_dir=os.path.join(tmp.name, "state"),
                               controller_port=self.ctrl.server_address[1],
                               listener_port_base=self.base,
                               listener_port_max=self.base + LISTENER_PORTS - 1)
        self.gw = Gateway(self.cfg, tmp.name)
        # First of all the cleanups: nothing may still be talking to the stubs when they stop.
        self.addCleanup(self._end_gateway)

    def tearDown(self):
        self.assertEqual(self.gw.stop(), 0)

    def _end_gateway(self):
        if self.gw.proc.poll() is None:
            self.gw.proc.kill()
            self.gw.proc.wait()
        for pool in self.pools.values():
            if pool.hold is not None:
                pool.hold.set()

    def under(self, path):
        return "/" + PREFIX + path

    def control(self, path, **kwargs):
        """A call under the prefix with the credential: (status, headers, body)."""
        kwargs.setdefault("auth", CREDENTIAL)
        return request(self.gw.http_port, "GET", self.under(path), **kwargs)

    def from_shell(self, path):
        """What the shell answers a client that reaches it directly: (status, body)."""
        conn = http.client.HTTPConnection(*self.shell.server_address, timeout=5)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def fetch(self, **kwargs):
        """One subscription fetch: its status and the profile it opened to, or None."""
        status, headers, body = request(self.gw.http_port, "GET", SUB, **kwargs)
        opened = age_testkit.decrypt(body, self.identity).decode("utf-8") if status == 200 else None
        return status, opened

    def inventory(self):
        """What the stub pools list now, per pool in listing order, as the profile builder normalises it."""
        return {pool: [self.pools[pool].instance(uid) for uid in self.pools[pool].instances]
                for pool in profile.POOLS}

    def node_names(self, found):
        return [profile.node_name(pool, inst["uid"]) for pool, listed in found.items() for inst in listed]

    def listeners_of(self, found):
        """The (name, node path) of the listener each instance of found gets."""
        return {(profile.node_name(pool, inst["uid"]), profile.node_path(pool, inst["uid"], self.cfg))
                for pool, listed in found.items() for inst in listed}

    def reload_named(self, index):
        return {(listener["name"], listener["ws-path"]) for listener in self.ctrl.reload(index)}

    def heard(self):
        """(port, head) of every head the stub listeners heard, lowest port first."""
        return [(srv.server_address[1], head) for srv in self.listeners for head in srv.heads]

    def proofs(self):
        """(method, target, port) of every plain GET the stub listeners heard."""
        return [request_of(head)[:2] + (port,) for port, head in self.heard() if not request_of(head)[2]]

    def assert_lists(self, found, **kwargs):
        """Fetch the subscription: it answers the profile of exactly found, node for node."""
        status, opened = self.fetch(**kwargs)
        self.assertEqual(status, 200)
        self.assertEqual([node["name"] for node in json.loads(opened)["proxies"]], self.node_names(found))
        self.assertEqual(opened, profile.build_profile_from(found, self.cfg))

class GatewaySystemTest(GatewayCase):
    def make_shell(self, pools):
        return StubShell(pools)

    def test_inventory_is_applied_before_the_first_request(self):
        found = self.inventory()
        # Nothing was asked of the gateway yet, and the controller holds one reload
        # that names exactly the stub pools' instances.
        self.assertEqual(self.ctrl.asks, [("PUT", "/configs")])
        self.assertEqual(self.reload_named(0), self.listeners_of(found))
        first = {listener["ws-path"]: listener["port"] for listener in self.ctrl.reload(0)}
        # Every instance's listener was asked for its own node path, by a plain GET on
        # the port that reload gave it: that is the applied inventory.
        self.assertEqual(sorted(self.proofs()), sorted(("GET", path, first[path]) for path in first))
        self.assertEqual(len(set(first.values())), sum(len(listed) for listed in found.values()))
        self.assertTrue(set(first.values()) <= set(range(self.base, self.base + LISTENER_PORTS)))
        self.assert_lists(found)
        # The first request found everything applied: it asked for no reload.
        self.assertEqual(len(self.ctrl.reloads), 1)

    def test_dashboard_and_pool_apis_answer_as_on_the_tailnet(self):
        status, headers, body = request(self.gw.http_port, "GET", self.under("/"))
        self.assertEqual((status, body, headers.get("WWW-Authenticate")), (401, b"", CHALLENGE))
        status, headers, body = self.control("/")
        self.assertEqual((status, headers.get("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertEqual(body, PAGE.replace(b'src="/pools.js"', b'src="/%s/pools.js"' % PREFIX.encode()))
        status, headers, body = self.control("/pools.js")
        self.assertEqual((status, headers.get("Content-Type")),
                         (200, "application/javascript; charset=utf-8"))
        self.assertEqual(body, POOLS_JS.replace(b'"/p/', b'"/%s/p/' % PREFIX.encode()))
        # A control endpoint answers what the shell answers a client that reaches it directly.
        for path in STATUS_PATHS:
            with self.subTest(path):
                status, headers, body = self.control(path)
                self.assertEqual((status, body), self.from_shell(path))

    def test_register_reaches_the_pool_and_the_next_fetch_lists_it(self):
        urn = self.pools["urn"]
        seen = list(urn.seen)
        target = self.under("/p/urn/register?uid=eta&country=us")
        # Without the credential the call stops at the gate: the pool is not asked.
        status, headers, body = request(self.gw.http_port, "GET", target)
        self.assertEqual((status, body, headers.get("WWW-Authenticate")), (401, b"", CHALLENGE))
        self.assertEqual(urn.seen, seen)
        reloads = len(self.ctrl.reloads)
        first = {listener["ws-path"]: listener["port"] for listener in self.ctrl.reload(0)}
        status, headers, body = self.control("/p/urn/register?uid=eta&country=us")
        # The path is the pool's own, without the prefix and the shell's /p/<pool>/, and the query came as sent.
        method, path, query, code, raw = urn.seen[-1]
        self.assertEqual((method, path, query), ("GET", "/register", "uid=eta&country=us"))
        # The caller got the pool's own answer.
        self.assertEqual((status, body), (code, raw))
        found = self.inventory()
        self.assert_lists(found)
        # The controller took the reload that carries the new instance; the others kept their ports.
        self.assertEqual(len(self.ctrl.reloads), reloads + 1)
        self.assertEqual(self.reload_named(-1), self.listeners_of(found))
        latest = {listener["ws-path"]: listener["port"] for listener in self.ctrl.reload(-1)}
        self.assertEqual({path: latest[path] for path in first}, first)

    def test_delete_reaches_the_pool_and_the_next_fetch_omits_it(self):
        foxy = self.pools["foxy"]
        reloads = len(self.ctrl.reloads)
        status, headers, body = self.control("/p/foxy/delete?uid=beta")
        method, path, query, code, raw = foxy.seen[-1]
        self.assertEqual((method, path, query), ("GET", "/delete", "uid=beta"))
        self.assertEqual((status, body), (code, raw))
        found = self.inventory()
        self.assertEqual(self.node_names(found), ["foxyvpn-alpha", "urn-gamma", "ws-delta", "vg-epsilon"])
        self.assert_lists(found)
        self.assertEqual(len(self.ctrl.reloads), reloads + 1)
        self.assertEqual(self.reload_named(-1), self.listeners_of(found))

    def test_fetch_and_register_in_parallel_end_with_one_inventory(self):
        before = self.inventory()
        # The fetch waits at urn's status until the register has landed: it lists the new instance.
        urn = self.pools["urn"]
        urn.hold = threading.Event()
        answers = queue.Queue()
        threading.Thread(target=lambda: answers.put(self.fetch()), daemon=True).start()
        self.assertTrue(urn.arrived.wait(5))
        self.assertEqual(self.control("/p/urn/register?uid=eta&country=us")[0], 200)
        urn.hold.set()
        status, opened = answers.get(timeout=10)
        middle = self.inventory()
        self.assertEqual((status, opened), (200, profile.build_profile_from(middle, self.cfg)))
        # The fetch reads ws after it read foxy: a register that lands meanwhile is not in it ...
        ws = self.pools["ws"]
        ws.hold = threading.Event()
        threading.Thread(target=lambda: answers.put(self.fetch()), daemon=True).start()
        self.assertTrue(ws.arrived.wait(5))
        self.assertEqual(self.control("/p/foxy/register?uid=zeta&country=jp")[0], 200)
        ws.hold.set()
        status, opened = answers.get(timeout=10)
        self.assertEqual((status, opened), (200, profile.build_profile_from(middle, self.cfg)))
        # ... but in the next one, and that is the one inventory applied at the end.
        after = self.inventory()
        self.assert_lists(after)
        self.assertEqual(len(self.ctrl.reloads), 3)
        for index, found in enumerate([before, middle, after]):
            with self.subTest(index):
                self.assertEqual(self.reload_named(index), self.listeners_of(found))
        ports = [{listener["ws-path"]: listener["port"] for listener in self.ctrl.reload(index)}
                 for index in range(3)]
        for earlier, later in zip(ports, ports[1:]):
            # An instance keeps its listener port across the reloads.
            self.assertEqual({path: later[path] for path in earlier}, earlier)

    def test_handshake_is_carried_to_its_own_instance_listener(self):
        ports = {listener["ws-path"]: listener["port"] for listener in self.ctrl.reload(0)}
        carried = []
        for pool, uid in [("foxy", "alpha"), ("vg", "epsilon")]:
            with self.subTest("%s/%s" % (pool, uid)):
                head = upgrade(profile.node_path(pool, uid, self.cfg))
                sock = connect(self.gw.relay_port)
                self.addCleanup(sock.close)
                sock.sendall(head + b"early data")
                self.assertEqual(recv_exact(sock, len(SWITCHING)), SWITCHING)
                self.assertEqual(recv_exact(sock, len(b"early data")), b"early data")
                sent = b"after the handshake"
                sock.sendall(sent)
                self.assertEqual(recv_exact(sock, len(sent)), sent)
                sock.close()
                # Every handshake reached its own instance's listener byte for byte, and no other.
                carried.append((ports[profile.node_path(pool, uid, self.cfg)], head))
                self.assertEqual(sorted((port, heard) for port, heard in self.heard() if request_of(heard)[2]),
                                 sorted(carried))


class RealShellPageTest(GatewayCase):
    def make_shell(self, pools):
        import server
        cfg = {"listen": "127.0.0.1",
               "host_allowlist": ["127.0.0.1"],
               "pools": {pool: {"label": LABELS[pool],
                                "upstream": "http://127.0.0.1:%d" % srv.server_address[1]}
                         for pool, srv in pools.items()}}
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f)
        self.addCleanup(os.unlink, path)
        saved = getattr(server, "CONFIG_PATH", None)
        server.CONFIG_PATH = path
        self.addCleanup(setattr, server, "CONFIG_PATH", saved)
        cache = server._CONFIG_CACHE
        server._CONFIG_CACHE = {"key": None, "cfg": None}
        self.addCleanup(setattr, server, "_CONFIG_CACHE", cache)
        return ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)

    def test_shell_pages_carry_the_prefix(self):
        status, headers, body = self.control("/")
        self.assertEqual((status, headers.get("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertIn(b'src="/%s/pools.js"' % PREFIX.encode(), body)
        self.assertNotIn(b'src="/pools.js"', body)
        status, headers, body = self.control("/pools.js")
        self.assertEqual((status, headers.get("Content-Type")),
                         (200, "application/javascript; charset=utf-8"))
        for pool in START:
            with self.subTest(pool):
                self.assertIn(b'"/%s/p/%s/"' % (PREFIX.encode(), pool.encode()), body)

    def test_vpngate_tab_is_the_shells_page_unchanged(self):
        status, headers, body = self.control("/p/vg/")
        self.assertEqual((status, headers.get("Content-Type")), (200, "text/html; charset=utf-8"))
        self.assertGreater(len(body), 1024)
        self.assertEqual((status, body), self.from_shell("/p/vg/"))


if __name__ == "__main__":
    unittest.main()
