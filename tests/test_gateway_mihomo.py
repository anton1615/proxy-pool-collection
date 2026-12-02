import contextlib
import http.client
import io
import json
import os
import queue
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
from gateway import config, mihomo, profile  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATEWAY_DIR = os.path.join(REPO, "webui", "gateway")
PREFIX = "abcdef12-3456-789a-bcde-f01234567890"
VLESS_UUID = "66666666-7777-8888-9999-000000000000"
# The stub child: a mihomo stand-in that reads the config the gateway wrote and
# serves the controller on the address named in it, without binding any listener.
STUB_CHILD = '''
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _answer(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if os.environ.get("STUB_CHILD_LOG"):
            with open(os.environ["STUB_CHILD_LOG"], "a") as fh:
                fh.write("%s %s\\n" % (self.command, self.path))
        self.send_response(204 if self.command == "PUT" else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_PUT = _answer


with open(sys.argv[2], encoding="utf-8") as fh:
    controller = json.load(fh)["external-controller"]
time.sleep(float(os.environ.get("STUB_CHILD_DELAY", "0")))
host, port = controller.rsplit(":", 1)
ThreadingHTTPServer((host, int(port)), Handler).serve_forever()
'''


def make_config(**overrides):
    cfg = {
        "prefix": PREFIX,
        "vless_uuid": VLESS_UUID,
        "basic_user": "owner",
        "basic_pass": "correct horse battery",
        "age_recipient": "age1" + "q" * 58,
        "shell_url": "http://127.0.0.1:1",
        "public_host": "gateway.test",
        "public_port": 443,
        "http_port": 0,
        "relay_port": 0,
        "state_dir": os.path.join(tempfile.gettempdir(), "ppc-mihomo-test-state"),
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


def found(pool, uid, port, ptype="socks5", host="127.0.0.1"):
    """One instance as the profile builder normalises it."""
    return {"pool": pool, "uid": uid, "type": ptype, "host": host, "port": port}


def answer(pool, *uids, host="127.0.0.1"):
    """Make the stub shell list uids on a pool, on local ports 20001 up."""
    entries = [(uid, 20001 + index) for index, uid in enumerate(uids)]
    if pool == "ws":
        body = {"nodes": [{"uid": uid, "socks": "socks5://%s:%d" % (host, port)} for uid, port in entries]}
    elif pool == "vg":
        body = {"clients": {uid: {"port": port} for uid, port in entries}}
    else:
        body = {"instances": [{"uid": uid, "proxy": "socks5://%s:%d" % (host, port)} for uid, port in entries]}
    Shell.bodies[profile.POOLS[pool].status] = body


def skip_line(pool, uid, event):
    """A log holding exactly one event line and nothing else."""
    return (r"\Appc gateway \S+Z event=%s pool=%s uid=%s\n\Z"
            % (re.escape(event), repr(pool), repr(uid)))


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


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
                sock.bind(("127.0.0.1", port))
                held.append(sock)
            return held
        except OSError:
            for sock in held:
                sock.close()


def listen(port, status):
    """One stub VLESS listener: answers whatever arrives with status, then closes."""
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
                    conn.sendall(b"HTTP/1.1 %d X\r\nContent-Length: 0\r\n\r\n" % status)
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()
    return sock


def request(port, method, target):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, target)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached within %ss" % timeout)
        time.sleep(0.01)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True

def stop(proc):
    """Test cleanup: end a helper process and reap it."""
    if proc.poll() is None:
        proc.kill()
    proc.wait()


class Shell(BaseHTTPRequestHandler):
    """Stands in for the reverse-proxy shell: answers each pool's status from a dict.

    A pool without an entry reports no instances; None makes its status unreadable.
    """
    protocol_version = "HTTP/1.1"
    bodies = {}
    # An Event: while it is set, every status read waits on it, so a test can hold a reconcile.
    release = None
    arrived = 0

    def log_message(self, *args):
        pass

    def do_GET(self):
        Shell.arrived += 1
        if Shell.release is not None:
            Shell.release.wait()
        body = Shell.bodies.get(self.path, {})
        raw = json.dumps(body if body is not None else {"error": "no such status"}).encode()
        self.send_response(200 if body is not None else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class ControllerHandler(BaseHTTPRequestHandler):
    """The controller's two routes; the server behind it decides what a reload does."""
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _answer(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._answer(200)

    def do_PUT(self):
        srv = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length))
        with srv.lock:
            srv.reloads.append((self.command, self.path, dict(self.headers), body))
            cut = srv.cut_reloads > 0
            if cut:
                srv.cut_reloads -= 1
        if cut:
            # The controller went away mid-request: the connection ends without a response.
            self.connection.shutdown(socket.SHUT_RDWR)
            self.close_connection = True
            return
        if srv.put_status == 204:
            srv.apply(json.loads(body["payload"])["listeners"])
        self._answer(srv.put_status)


class StubController(ThreadingHTTPServer):
    """Stands in for mihomo's controller: answers /version and applies a reload by binding its listeners."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ControllerHandler)
        self.lock = threading.Lock()
        self.reloads = []
        self.put_status = 204
        # Reloads, the next ones, that end without a response.
        self.cut_reloads = 0
        # Listener ports that stay unbound after a reload, and the status each bound one answers.
        self.refused = frozenset()
        self.statuses = {}
        self.sockets = {}

    def apply(self, listeners):
        wanted = sorted({listener["port"] for listener in listeners} - self.refused)
        for port, sock in list(self.sockets.items()):
            if port not in wanted:
                del self.sockets[port]
                sock.shutdown(socket.SHUT_RDWR)
                sock.close()
        for port in wanted:
            if port not in self.sockets:
                self.sockets[port] = listen(port, self.statuses.get(port, 400))

    def reset(self):
        for sock in self.sockets.values():
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
        self.sockets.clear()
        self.reloads.clear()
        self.put_status = 204
        self.cut_reloads = 0
        self.refused = frozenset()
        self.statuses = {}


def reset_stubs():
    Shell.bodies = {}
    Shell.release = None
    Shell.arrived = 0
    CTRL.reset()


def setUpModule():
    global SHELL, CTRL
    SHELL = ThreadingHTTPServer(("127.0.0.1", 0), Shell)
    CTRL = StubController()
    for srv in (SHELL, CTRL):
        threading.Thread(target=srv.serve_forever, daemon=True).start()


def tearDownModule():
    reset_stubs()
    for srv in (SHELL, CTRL):
        srv.shutdown()
        srv.server_close()


class ReconcileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ppc-mihomo-")
        self.addCleanup(self.tmp.cleanup)
        reset_stubs()
        # The listener range is held until the stub controller is about to bind it.
        self.held = hold_ports(6)
        for sock in self.held:
            self.addCleanup(sock.close)
        self.base = self.held[0].getsockname()[1]
        self.cfg = make_config(shell_url="http://127.0.0.1:%d" % SHELL.server_address[1],
                               state_dir=self.tmp.name,
                               controller_port=CTRL.server_address[1],
                               listener_port_base=self.base, listener_port_max=self.base + 5)
        self.mgr = mihomo.Mihomo(self.cfg)
        self.addCleanup(self.mgr.close)

    def release_ports(self):
        for sock in self.held:
            sock.close()
        self.held = []

    def test_config_names_each_listener_after_its_node(self):
        target = {"foxy/a": found("foxy", "a", 20001), "urn/b": found("urn", "b", 20002),
                  "vg/c": found("vg", "c", 20003, "http")}
        ports = mihomo.assign_ports(target, {}, 17881, 17980)
        config = mihomo.build_config(target, ports, self.cfg)
        proxies = {proxy["name"]: proxy for proxy in config["proxies"]}
        self.assertEqual(len(proxies), 3)
        listeners = {listener["name"]: listener for listener in config["listeners"]}
        self.assertEqual(len(listeners), 3)
        self.assertEqual(len({listener["port"] for listener in listeners.values()}), 3)
        for key, inst in target.items():
            name = profile.node_name(inst["pool"], inst["uid"])
            listener = listeners[name]
            self.assertEqual(listener["type"], "vless")
            self.assertEqual(listener["listen"], "127.0.0.1")
            self.assertEqual(listener["allow-insecure"], True)
            self.assertEqual(listener["port"], ports[key])
            # The listener is pinned to the proxy definition that is its own instance.
            self.assertEqual(listener["proxy"], name)
            self.assertEqual((proxies[name]["type"], proxies[name]["server"], proxies[name]["port"]),
                             (inst["type"], inst["host"], inst["port"]))
            self.assertEqual(listener["ws-path"], profile.node_path(inst["pool"], inst["uid"], self.cfg))
            self.assertEqual(listener["users"], [{"username": "owner", "uuid": VLESS_UUID}])
        self.assertEqual(config["external-controller"], "127.0.0.1:%d" % self.cfg["controller_port"])
        self.assertEqual(config["rules"], ["MATCH,DIRECT"])

    def test_new_instance_keeps_old_ports_and_delete_frees_its_port(self):
        answer("foxy", "b", "c", "d")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        before = dict(self.mgr.listeners)
        answer("foxy", "a", "b", "c", "d")
        self.assertTrue(self.mgr.reconcile())
        self.assertEqual({key: self.mgr.listeners[key] for key in before}, before)
        self.assertEqual(self.mgr.listeners["foxy/a"], self.base + 3)
        answer("foxy", "a", "c", "d")
        self.assertTrue(self.mgr.reconcile())
        freed = before["foxy/b"]
        self.assertEqual(self.mgr.listeners,
                         {"foxy/a": self.base + 3, "foxy/c": before["foxy/c"], "foxy/d": before["foxy/d"]})
        answer("foxy", "a", "c", "d", "e")
        self.assertTrue(self.mgr.reconcile())
        self.assertEqual(self.mgr.listeners["foxy/e"], freed)
        with open(os.path.join(self.tmp.name, mihomo.PORTS_NAME), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), self.mgr.ports)
        self.assertEqual(self.mgr.ports, self.mgr.listeners)

    def test_inventory_above_maximum_fails_with_one_line(self):
        answer("foxy", "a", "b")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        applied, reloads = dict(self.mgr.listeners), len(CTRL.reloads)
        self.cfg["listener_port_max"] = self.base + 1
        answer("foxy", "a", "b", "c")
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertFalse(self.mgr.reconcile())
        self.assertRegex(log.getvalue(), skip_line(None, None, "listener_ports_exhausted"))
        self.assertEqual(self.mgr.listeners, applied)
        self.assertEqual(len(CTRL.reloads), reloads)

    def test_reload_is_a_put_of_the_payload_and_applies_what_answers(self):
        answer("foxy", "a", "b")
        self.release_ports()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertTrue(self.mgr.reconcile())
        self.assertEqual(log.getvalue(), "")
        method, path, headers, body = CTRL.reloads[-1]
        self.assertEqual((method, path), ("PUT", "/configs"))
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(sorted(body), ["payload"])
        with open(os.path.join(self.tmp.name, mihomo.CONFIG_NAME), encoding="utf-8") as fh:
            # What was sent is what the state directory holds.
            self.assertEqual(body["payload"], fh.read())
        config = json.loads(body["payload"])
        self.assertEqual([listener["name"] for listener in config["listeners"]], ["foxyvpn-a", "foxyvpn-b"])
        self.assertEqual({listener["port"] for listener in config["listeners"]}, {self.base, self.base + 1})
        self.assertEqual(self.mgr.listeners, {"foxy/a": self.base, "foxy/b": self.base + 1})

    def test_listener_that_refuses_is_left_out_and_logged(self):
        answer("foxy", "a", "b")
        CTRL.refused = {self.base + 1}
        self.release_ports()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertFalse(self.mgr.reconcile())
        self.assertRegex(log.getvalue(), skip_line("foxy", "b", "listener_unbound"))
        self.assertEqual(self.mgr.listeners, {"foxy/a": self.base})
        # The refused instance keeps its port for the next reload.
        self.assertEqual(self.mgr.ports, {"foxy/a": self.base, "foxy/b": self.base + 1})

    def test_listener_answering_400_or_500_counts_as_bound(self):
        answer("foxy", "a", "b", "c")
        CTRL.statuses = {self.base: 400, self.base + 1: 500, self.base + 2: 404}
        self.release_ports()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertTrue(self.mgr.reconcile())
        self.assertEqual(log.getvalue(), "")
        self.assertEqual(self.mgr.listeners,
                         {"foxy/a": self.base, "foxy/b": self.base + 1, "foxy/c": self.base + 2})

    def test_failing_controller_leaves_applied_unchanged_with_one_line(self):
        answer("foxy", "a")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        applied, reloads = dict(self.mgr.listeners), len(CTRL.reloads)
        answer("foxy", "a", "b")
        cases = {"controller answers 500": (CTRL.server_address[1], 500),
                 "controller refuses": (free_port(), 204)}
        with mock.patch.object(mihomo, "RELOAD_TIMEOUT", 0.3):
            for label, (port, status) in cases.items():
                with self.subTest(label):
                    CTRL.put_status = status
                    self.cfg["controller_port"] = port
                    log = io.StringIO()
                    with contextlib.redirect_stderr(log):
                        self.assertFalse(self.mgr.reconcile())
                    self.assertRegex(log.getvalue(), skip_line(None, None, "controller_reload_failed"))
                    self.assertEqual(self.mgr.listeners, applied)
        self.assertEqual(len(CTRL.reloads), reloads + 1)
        # The controller is back: the same inventory is applied by the next reconcile.
        self.cfg["controller_port"] = CTRL.server_address[1]
        CTRL.put_status = 204
        self.assertTrue(self.mgr.reconcile())
        self.assertEqual(sorted(self.mgr.listeners), ["foxy/a", "foxy/b"])

    def test_reload_that_lost_its_answer_is_asked_again(self):
        answer("foxy", "a")
        self.release_ports()
        CTRL.cut_reloads = 1
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertTrue(self.mgr.reconcile())
        self.assertEqual(log.getvalue(), "")
        self.assertEqual(len(CTRL.reloads), 2)
        self.assertEqual(sorted(self.mgr.listeners), ["foxy/a"])

    def test_two_reloads_without_an_answer_fail_with_one_line(self):
        answer("foxy", "a")
        self.release_ports()
        CTRL.cut_reloads = 2
        log = io.StringIO()
        with mock.patch.object(mihomo, "RELOAD_TIMEOUT", 0.3), contextlib.redirect_stderr(log):
            self.assertFalse(self.mgr.reconcile())
        self.assertRegex(log.getvalue(), skip_line(None, None, "controller_reload_failed"))
        self.assertEqual(len(CTRL.reloads), 2)
        self.assertEqual(self.mgr.listeners, {})

    def test_refused_reload_forces_the_next_reconcile_to_reload(self):
        answer("foxy", "a")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        answer("foxy", "a", "b")
        CTRL.put_status = 500
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertFalse(self.mgr.reconcile())
        self.assertRegex(log.getvalue(), skip_line(None, None, "controller_reload_failed"))
        # Back on the inventory that was last verified: it is reloaded, not trusted.
        answer("foxy", "a")
        CTRL.put_status = 204
        refused = len(CTRL.reloads)
        self.assertTrue(self.mgr.reconcile())
        # The refused attempt counts as a PUT: one more means the verified inventory was reloaded.
        self.assertEqual(len(CTRL.reloads), refused + 1)

    def test_same_inventory_fetches_no_reload_and_concurrent_fetches_one(self):
        answer("foxy", "a")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        self.assertTrue(self.mgr.reconcile())
        self.assertEqual(len(CTRL.reloads), 1)
        answer("foxy", "a", "b")
        results, threads = [], []
        for _ in range(2):
            thread = threading.Thread(target=lambda: results.append(self.mgr.reconcile()))
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(results), [True, True])
        self.assertEqual(len(CTRL.reloads), 2)
        self.assertEqual(sorted(self.mgr.listeners), ["foxy/a", "foxy/b"])

    def test_emptied_pool_keeps_its_listeners_until_the_hold_passes(self):
        answer("foxy", "a")
        answer("urn", "b")
        self.release_ports()
        clock = [1000.0]
        with mock.patch.object(mihomo, "monotonic", lambda: clock[0]):
            self.assertTrue(self.mgr.reconcile())
            kept = dict(self.mgr.listeners)
            answer("foxy")
            reloads = len(CTRL.reloads)
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.assertFalse(self.mgr.reconcile())
            self.assertRegex(log.getvalue(), skip_line("foxy", None, "pool_empty_kept"))
            self.assertEqual(self.mgr.listeners, kept)
            self.assertEqual(len(CTRL.reloads), reloads)
            clock[0] += 899
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.assertFalse(self.mgr.reconcile())
            self.assertEqual(self.mgr.listeners, kept)
            # A fetch 15 minutes after the first empty one is still empty: the empty inventory applies.
            clock[0] += 1
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.assertTrue(self.mgr.reconcile())
            self.assertEqual(log.getvalue(), "")
            self.assertEqual(self.mgr.listeners, {"urn/b": kept["urn/b"]})
            self.assertEqual(self.mgr.ports, {"urn/b": kept["urn/b"]})
            self.assertEqual(len(CTRL.reloads), reloads + 1)

    def test_instance_seen_in_between_clears_the_wait(self):
        answer("foxy", "a")
        self.release_ports()
        clock = [1000.0]
        with mock.patch.object(mihomo, "monotonic", lambda: clock[0]):
            self.assertTrue(self.mgr.reconcile())
            answer("foxy")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(self.mgr.reconcile())
            clock[0] = 1500.0
            answer("foxy", "a")
            self.assertTrue(self.mgr.reconcile())
            # 1000 seconds after the first empty fetch, but 300 after the instance came back.
            clock[0] = 1800.0
            answer("foxy")
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                self.assertFalse(self.mgr.reconcile())
            self.assertRegex(log.getvalue(), skip_line("foxy", None, "pool_empty_kept"))
            self.assertEqual(self.mgr.listeners, {"foxy/a": self.base})

    def test_unreadable_pool_fails_the_reconcile_and_keeps_listeners(self):
        answer("foxy", "a")
        answer("urn", "b")
        self.release_ports()
        self.assertTrue(self.mgr.reconcile())
        kept = dict(self.mgr.listeners)
        reloads = len(CTRL.reloads)
        # urn's status is gone from the shell: the fetch answers 404.
        Shell.bodies[profile.POOLS["urn"].status] = None
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertFalse(self.mgr.reconcile())
        self.assertRegex(log.getvalue(), skip_line("urn", None, "status_unreadable"))
        self.assertEqual(self.mgr.listeners, kept)
        self.assertEqual(len(CTRL.reloads), reloads)

    def test_pool_left_out_of_pools_is_never_read(self):
        # vg is retired: the shell no longer knows it, and the config no longer serves it.
        answer("foxy", "a")
        Shell.bodies[profile.POOLS["vg"].status] = None
        mgr = mihomo.Mihomo(config.validate(dict(self.cfg, pools=["foxy", "urn", "ws"])))
        self.addCleanup(mgr.close)
        self.release_ports()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertTrue(mgr.reconcile())
        self.assertEqual(sorted(mgr.listeners), ["foxy/a"])
        self.assertNotIn("status_unreadable", log.getvalue())

    def test_state_directory_and_files_are_private(self):
        state = os.path.join(self.tmp.name, "state")
        self.cfg["state_dir"] = state
        mgr = mihomo.Mihomo(self.cfg)
        self.addCleanup(mgr.close)
        self.assertEqual(stat.S_IMODE(os.stat(state).st_mode), 0o700)
        answer("foxy", "a")
        self.release_ports()
        self.assertTrue(mgr.reconcile())
        self.assertEqual(sorted(os.listdir(state)), [mihomo.CONFIG_NAME, mihomo.PORTS_NAME])
        for name in (mihomo.CONFIG_NAME, mihomo.PORTS_NAME):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(state, name)).st_mode), 0o600, name)

    def test_two_dead_reports_within_the_interval_lead_to_one_reconcile(self):
        runs = []
        with mock.patch.object(mihomo, "DEAD_INTERVAL", 0.3), \
                mock.patch.object(self.mgr, "reconcile", side_effect=lambda: runs.append(1)):
            self.mgr.start()
            self.mgr.report_dead()
            wait_until(lambda: len(runs) == 1)
            # The second refused connection arrives once the first reconcile has run,
            # inside the interval.
            time.sleep(0.1)
            self.mgr.report_dead()
            time.sleep(0.5)
            self.assertEqual(runs, [1])
            # A report after the interval is a new request.
            self.mgr.report_dead()
            wait_until(lambda: len(runs) == 2)
            time.sleep(0.6)
            self.assertEqual(runs, [1, 1])


class ChildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ppc-mihomo-child-")
        self.addCleanup(self.tmp.cleanup)
        reset_stubs()
        for pool in profile.POOLS:
            answer(pool)

    def write_child(self):
        path = os.path.join(self.tmp.name, "stub-mihomo")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("#!%s\n%s" % (sys.executable, STUB_CHILD))
        os.chmod(path, 0o700)
        return path

    def child_config(self, **overrides):
        overrides.setdefault("mihomo_bin", self.write_child())
        return make_config(shell_url="http://127.0.0.1:%d" % SHELL.server_address[1],
                           state_dir=os.path.join(self.tmp.name, "state"),
                           controller_port=free_port(), **overrides)

    def pid_file(self, cfg):
        with open(os.path.join(cfg["state_dir"], mihomo.PID_NAME), encoding="utf-8") as fh:
            return int(fh.read())

    def test_empty_binary_starts_no_process(self):
        with mock.patch.object(mihomo.subprocess, "Popen") as popen:
            mgr = mihomo.Mihomo(self.child_config(mihomo_bin=""))
            self.addCleanup(mgr.close)
            mgr.start()
            with contextlib.redirect_stderr(io.StringIO()):
                mgr.reconcile()
        popen.assert_not_called()
        self.assertIsNone(mgr.proc)
        self.assertFalse(os.path.exists(os.path.join(mgr.cfg["state_dir"], mihomo.PID_NAME)))

    def test_start_waits_for_version_and_close_terminates_the_child(self):
        cfg = self.child_config()
        with mock.patch.dict(os.environ, {"STUB_CHILD_DELAY": "0.5"}):
            mgr = mihomo.Mihomo(cfg)
            self.addCleanup(mgr.close)
            begun = time.monotonic()
            mgr.start()
            # The child opens its controller half a second in: start came back only after /version answered.
            self.assertGreaterEqual(time.monotonic() - begun, 0.5)
            self.assertIsNone(mgr.proc.poll())
            self.assertEqual(self.pid_file(cfg), mgr.proc.pid)
            self.assertEqual(request(cfg["controller_port"], "GET", "/version")[0], 200)
            mgr.close()
            self.assertIsNotNone(mgr.proc.poll())
            self.assertFalse(alive(mgr.proc.pid))
            self.assertFalse(os.path.exists(os.path.join(cfg["state_dir"], mihomo.PID_NAME)))

    def test_start_gives_up_on_version_after_the_deadline(self):
        cfg = self.child_config()
        with mock.patch.dict(os.environ, {"STUB_CHILD_DELAY": "30"}), \
                mock.patch.object(mihomo, "READY_TIMEOUT", 0.3):
            mgr = mihomo.Mihomo(cfg)
            self.addCleanup(mgr.close)
            begun = time.monotonic()
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                mgr.start()
            self.assertLess(time.monotonic() - begun, 5)
            self.assertIsNone(mgr.proc.poll())
            self.assertRegex(log.getvalue(), skip_line(None, None, "child_not_ready"))
            mgr.close()
            self.assertIsNotNone(mgr.proc.poll())

    def test_child_still_starting_is_awaited_not_reloaded(self):
        cfg = self.child_config()
        answer("foxy", "a")
        # The child answers /version half a second in, long after the deadline start() waited.
        with mock.patch.dict(os.environ, {"STUB_CHILD_DELAY": "0.5"}), \
                mock.patch.object(mihomo, "READY_TIMEOUT", 0.1), \
                mock.patch.object(mihomo, "RELOAD_TIMEOUT", 0.3):
            mgr = mihomo.Mihomo(cfg)
            self.addCleanup(mgr.close)
            log = io.StringIO()
            with contextlib.redirect_stderr(log):
                mgr.start()
                deadline = time.monotonic() + 5
                while "listener_unbound" not in log.getvalue() and time.monotonic() < deadline:
                    mgr.reconcile()
        # Every reload reached a controller; the stub child binds nothing, so its listener stays unbound.
        self.assertRegex(log.getvalue(), r"event=listener_unbound pool='foxy' uid='a'")
        self.assertNotIn("controller_reload_failed", log.getvalue())

    def test_respawned_child_is_awaited_again(self):
        cfg = self.child_config()
        answer("foxy", "a")
        with mock.patch.object(mihomo, "READY_TIMEOUT", 0.1), \
                mock.patch.object(mihomo, "RELOAD_TIMEOUT", 0.3):
            mgr = mihomo.Mihomo(cfg)
            self.addCleanup(mgr.close)
            mgr.start()
            mgr.proc.kill()
            mgr.proc.wait()
            # The respawn answers /version long after the deadline: the earlier child's answer counts for nothing.
            with mock.patch.dict(os.environ, {"STUB_CHILD_DELAY": "30"}):
                log = io.StringIO()
                with contextlib.redirect_stderr(log):
                    self.assertFalse(mgr.reconcile())
                    self.assertFalse(mgr.reconcile())
            self.assertEqual(log.getvalue().count("event=child_not_ready"), 2)
            self.assertNotIn("controller_reload_failed", log.getvalue())

    def test_close_ends_the_child_while_a_reconcile_holds_the_lock(self):
        cfg = self.child_config()
        mgr = mihomo.Mihomo(cfg)
        self.addCleanup(mgr.close)
        mgr.start()
        child = mgr.proc
        held, release = threading.Event(), threading.Event()

        def hold():
            with mgr._lock:
                held.set()
                # Longer than wait_until's deadline: only close ending the child first lets the test pass.
                release.wait(30)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        self.assertTrue(held.wait(5))
        closer = threading.Thread(target=mgr.close, daemon=True)
        closer.start()
        # The child ends while the lock is still held: a long reconcile cannot hold up the exit.
        wait_until(lambda: child.poll() is not None)
        self.assertFalse(release.is_set())
        release.set()
        closer.join(5)
        self.assertFalse(closer.is_alive())
        self.assertFalse(os.path.exists(os.path.join(cfg["state_dir"], mihomo.PID_NAME)))

    def test_missing_binary_is_logged_and_nothing_is_started(self):
        cfg = self.child_config(mihomo_bin=os.path.join(self.tmp.name, "no-such-mihomo"))
        mgr = mihomo.Mihomo(cfg)
        self.addCleanup(mgr.close)
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            mgr.start()
        self.assertRegex(log.getvalue(), skip_line(None, None, "child_start_failed"))
        self.assertIsNone(mgr.proc)
        self.assertFalse(os.path.exists(os.path.join(cfg["state_dir"], mihomo.PID_NAME)))

    def test_stale_pid_of_another_program_is_left_running(self):
        cfg = self.child_config()
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(stop, other)
        mgr = mihomo.Mihomo(cfg)
        self.addCleanup(mgr.close)
        # An earlier run left its pid file behind, but the number now belongs to another program.
        with open(os.path.join(cfg["state_dir"], mihomo.PID_NAME), "w", encoding="utf-8") as fh:
            fh.write("%d\n" % other.pid)
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            mgr.start()
        self.assertRegex(log.getvalue(),
                         r"\Appc gateway \S+Z event=stale_pid_left_alone pid=\d+ "
                         r"pool=None uid=None\n\Z")
        self.assertIsNone(other.poll())
        # The pid file now names the gateway's own child.
        self.assertEqual(self.pid_file(cfg), mgr.proc.pid)

    def test_stale_pid_of_the_configured_binary_is_signalled(self):
        stale = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(stop, stale)
        # The interpreter is the configured binary, and it is what the stale pid runs.
        cfg = self.child_config(mihomo_bin=sys.executable)
        mgr = mihomo.Mihomo(cfg)
        self.addCleanup(mgr.close)
        with open(os.path.join(cfg["state_dir"], mihomo.PID_NAME), "w", encoding="utf-8") as fh:
            fh.write("%d\n" % stale.pid)
        # The child the interpreter starts on -f exits at once with a complaint: keep it out of the output.
        popen = subprocess.Popen
        with mock.patch.object(mihomo.subprocess, "Popen",
                               side_effect=lambda *a, **k: popen(*a, stderr=subprocess.DEVNULL, **k)), \
                contextlib.redirect_stderr(io.StringIO()):
            mgr.start()
        self.assertEqual(stale.wait(timeout=5), -signal.SIGTERM)
        mgr.close()

    def test_dead_child_is_restarted_before_the_reload(self):
        cfg = self.child_config()
        log_path = os.path.join(self.tmp.name, "child.log")
        with mock.patch.dict(os.environ, {"STUB_CHILD_LOG": log_path}):
            mgr = mihomo.Mihomo(cfg)
            self.addCleanup(mgr.close)
            mgr.start()
            old = mgr.proc.pid
            mgr.proc.kill()
            mgr.proc.wait()
            self.assertTrue(mgr.reconcile())
        self.assertNotEqual(mgr.proc.pid, old)
        self.assertIsNone(mgr.proc.poll())
        self.assertEqual(self.pid_file(cfg), mgr.proc.pid)
        with open(log_path, encoding="utf-8") as fh:
            # The restarted child was asked for /version and then reloaded, although nothing changed.
            self.assertRegex(fh.read(), r"GET /version\nPUT /configs\n\Z")

    def test_reconcile_thread_survives_a_status_no_adapter_reads(self):
        cfg = self.child_config()
        # What the thread asked of the child is in the child's own log: the controller it
        # talks to is the child's, not the stub the other tests read.
        asked = os.path.join(self.tmp.name, "child.log")

        def asked_reload():
            try:
                with open(asked, encoding="utf-8") as fh:
                    return "PUT /configs" in fh.read()
            except FileNotFoundError:
                return False

        mgr = mihomo.Mihomo(cfg)
        self.addCleanup(mgr.close)
        log = io.StringIO()
        with mock.patch.dict(os.environ, {"STUB_CHILD_LOG": asked}), \
                mock.patch.object(mihomo, "DEAD_INTERVAL", 0.05), contextlib.redirect_stderr(log):
            mgr.start()
            answer("foxy")
            Shell.bodies[profile.POOLS["foxy"].status] = []
            mgr.report_dead()
            wait_until(lambda: "reconcile_error_AttributeError" in log.getvalue())
            self.assertTrue(mgr._thread.is_alive())
            # A report that lands in the pause after a run counts as that run's: let the pause end first.
            time.sleep(0.2)
            answer("foxy")
            mgr.report_dead()
            wait_until(asked_reload)


class EntryPointTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ppc-mihomo-entry-")
        self.addCleanup(self.tmp.cleanup)
        reset_stubs()
        # The shell holds the gateway's first reconcile until the test has sent its request.
        Shell.release = threading.Event()

    def launch(self, cfg):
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
        return proc, lines

    def config(self, **overrides):
        overrides.setdefault("controller_port", CTRL.server_address[1])
        return make_config(shell_url="http://127.0.0.1:%d" % SHELL.server_address[1],
                           state_dir=os.path.join(self.tmp.name, "state"), **overrides)

    def test_entry_point_reconciles_before_its_first_answer(self):
        answer("foxy", "a")
        held = hold_ports(1)
        base = held[0].getsockname()[1]
        http_port = free_port()
        proc, lines = self.launch(self.config(http_port=http_port, listener_port_base=base,
                                              listener_port_max=base))
        wait_until(lambda: Shell.arrived >= 1)
        for sock in held:
            sock.close()
        answers = queue.Queue()
        threading.Thread(target=lambda: answers.put(request(http_port, "GET", "/")), daemon=True).start()
        # The reconcile is held at the shell: the request gets no answer yet and nothing was reloaded.
        time.sleep(0.5)
        self.assertTrue(answers.empty())
        self.assertEqual(CTRL.reloads, [])
        Shell.release.set()
        status, body = answers.get(timeout=10)
        self.assertEqual((status, body), (404, b""))
        self.assertEqual(len(CTRL.reloads), 1)
        time.sleep(0.3)
        self.assertEqual(len(CTRL.reloads), 1)
        self.assertIn("http://127.0.0.1:%d" % http_port, lines.get(timeout=5))
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 0)
        proc.stderr.close()

    def test_entry_point_terminates_the_child_on_sigterm(self):
        Shell.release.set()
        child = os.path.join(self.tmp.name, "stub-mihomo")
        with open(child, "w", encoding="utf-8") as fh:
            fh.write("#!%s\n%s" % (sys.executable, STUB_CHILD))
        os.chmod(child, 0o700)
        cfg = self.config(mihomo_bin=child, controller_port=free_port(), http_port=free_port())
        proc, lines = self.launch(cfg)
        deadline = time.monotonic() + 15
        while "ppc gateway on http://" not in lines.get(timeout=max(deadline - time.monotonic(), 0.1)):
            self.assertLess(time.monotonic(), deadline)
        pid_file = os.path.join(cfg["state_dir"], mihomo.PID_NAME)
        wait_until(lambda: os.path.exists(pid_file))
        with open(pid_file, encoding="utf-8") as fh:
            pid = int(fh.read())
        self.assertTrue(alive(pid))
        # A failed run must not leave the child behind either.
        self.addCleanup(lambda: alive(pid) and os.kill(pid, signal.SIGKILL))
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertFalse(alive(pid))
        self.assertFalse(os.path.exists(pid_file))
        proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
