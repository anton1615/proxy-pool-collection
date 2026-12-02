import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REG = os.path.join(REPO, "shared-mihomo", "api", "register.py")


class StubController(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fail = False

    def log_message(self, *a):
        pass

    def _respond(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if StubController.fail:
            return self._respond({"error": "down"}, 502)
        if self.path.startswith("/providers/proxies/hub"):
            return self._respond({"proxies": [
                {"name": "VG-JP-1.1.1.1", "alive": True},
                {"name": "VG-US-2.2.2.2", "alive": True},
                {"name": "VG-DE-3.3.3.3", "alive": False}]})
        if self.path.startswith("/connections"):
            return self._respond({"connections": []})
        return self._respond({})

    def do_PUT(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self._respond({})

    def do_DELETE(self):
        self._respond({})


class RegisterApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctrl = ThreadingHTTPServer(("127.0.0.1", 0), StubController)
        threading.Thread(target=cls.ctrl.serve_forever, daemon=True).start()
        ctrl_url = "http://127.0.0.1:%d" % cls.ctrl.server_address[1]
        cls.state = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        cls.state.close()
        cls.cooldown = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        cls.cooldown.close()
        cls.alive = os.path.join(tempfile.mkdtemp(), "alive-nodes.json")
        os.environ["SHARED_MIHOMO_API"] = ctrl_url
        os.environ["SHARED_MIHOMO_REG_STATE"] = cls.state.name
        os.environ["SHARED_MIHOMO_COOLDOWN_STATE"] = cls.cooldown.name
        os.environ["SHARED_MIHOMO_ALIVE_NODES"] = cls.alive
        os.environ["SHARED_MIHOMO_REG_BIND"] = "127.0.0.1"
        os.environ["SHARED_MIHOMO_REG_PORT"] = "0"
        spec = importlib.util.spec_from_file_location("register_api", REG)
        cls.mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.mod)
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.ctrl.shutdown()
        os.unlink(cls.state.name)
        os.unlink(cls.cooldown.name)
        if os.path.exists(cls.alive):
            os.unlink(cls.alive)

    def get(self, path):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_full_lifecycle(self):
        code, reg = self.get("/register?uid=alpha")
        self.assertEqual(code, 200)
        self.assertIn(reg["port"], self.mod.PORTS)
        self.assertTrue(reg["node"].startswith("VG-"))
        self.assertEqual(reg["proxy"], "http://127.0.0.1:%d" % reg["port"])
        code, status = self.get("/status")
        self.assertEqual(code, 200)
        self.assertIn("alpha", status["clients"])
        code, rot = self.get("/rotate?uid=alpha")
        self.assertEqual(code, 200)
        self.assertIn("killed_idle_conns", rot)
        self.assertEqual(rot["uid"], "alpha")
        code, nodes = self.get("/nodes")
        self.assertEqual(code, 200)
        self.assertIn("VG-JP-1.1.1.1", nodes["nodes"])
        code, dele = self.get("/delete?uid=alpha")
        self.assertEqual(code, 200)
        self.assertTrue(dele["deleted"])

    def test_unknown_uid_rotate_404(self):
        code, _ = self.get("/rotate?uid=ghost")
        self.assertEqual(code, 404)

    def test_missing_uid_400(self):
        code, _ = self.get("/rotate")
        self.assertEqual(code, 400)

    def test_safe_idle_grace_default(self):
        self.assertGreaterEqual(self.mod.KILL_RESP_GRACE, 15)

    def test_controller_failure_is_502(self):
        StubController.fail = True
        try:
            code, _ = self.get("/register?uid=beta")
            self.assertEqual(code, 502)
        finally:
            StubController.fail = False


    def cooldown_file(self):
        with open(self.cooldown.name, encoding="utf-8") as fh:
            return json.load(fh)

    def write_alive(self, ips):
        with open(self.alive, "w", encoding="utf-8") as fh:
            json.dump({"nodes": [{"ip": ip} for ip in ips]}, fh)
        self.addCleanup(self.drop_alive)

    def drop_alive(self):
        if os.path.exists(self.alive):
            os.unlink(self.alive)

    def test_cooldown_short_and_long(self):
        self.get("/register?uid=cd-a")
        before = time.time()
        code, cd = self.get("/cooldown?uid=cd-a&mode=short")
        self.assertEqual(code, 200)
        self.assertTrue(cd["target"].startswith("VG-"))
        self.assertGreater(cd["until"], before + 3500)
        self.assertLess(cd["until"], before + 3700)
        self.assertIn("cd-a", self.cooldown_file())
        before = time.time()
        code, cd = self.get("/cooldown?uid=cd-a&mode=long")
        self.assertEqual(code, 200)
        self.assertGreater(cd["until"], before + 86300)
        self.assertEqual(len(self.cooldown_file()["cd-a"]), 1)

    def test_cooldown_target_and_cidr(self):
        code, cd = self.get("/cooldown?uid=cd-b&target=VG-JP-1.1.1.1&mode=long&cidr=24")
        self.assertEqual(code, 200)
        self.assertEqual(cd["cidr"], 24)
        entry = [e for e in self.cooldown_file()["cd-b"] if e["target"] == "VG-JP-1.1.1.1"][0]
        self.assertEqual(entry["ip"], "1.1.1.1")
        self.assertEqual(entry["prefix"], 24)
        code, cd = self.get("/cooldown?uid=cd-b&target=2.2.2.2&mode=short")
        self.assertEqual(code, 200)
        self.assertIsNone(cd["cidr"])
        code, cd = self.get("/cooldown?uid=cd-b&target=VG-US-9.9.9.9&mode=short")
        self.assertEqual(code, 200)

    def test_cooldown_errors(self):
        self.assertEqual(self.get("/cooldown?mode=short")[0], 400)
        self.assertEqual(self.get("/cooldown?uid=cd-c&mode=week")[0], 400)
        self.assertEqual(self.get("/cooldown?uid=cd-c&mode=short&cidr=33")[0], 400)
        self.assertEqual(self.get("/cooldown?uid=cd-c&mode=short&cidr=x")[0], 400)

    def test_cooldown_unregistered_uid(self):
        self.assertEqual(self.get("/cooldown?uid=ghost&target=2.2.2.2&mode=short")[0], 200)
        self.assertEqual(self.get("/cooldown?uid=ghost&mode=short")[0], 404)

    def test_cooldown_broken_file_starts_empty(self):
        with open(self.cooldown.name, "w", encoding="utf-8") as fh:
            fh.write("not json")
        code, _ = self.get("/cooldown?uid=cd-d&target=2.2.2.2&mode=short")
        self.assertEqual(code, 200)
        self.assertIn("cd-d", self.cooldown_file())

    def test_cooldown_file_from_the_earlier_build(self):
        with open(self.cooldown.name, "w", encoding="utf-8") as fh:
            json.dump({"cd-old": {"1.1.1.1": time.time() + 3600}}, fh)
        code, reg = self.get("/register?uid=cd-old")
        self.assertEqual(code, 200)
        self.assertEqual(reg["node"], "VG-US-2.2.2.2")
        self.assertNotIn("warning", reg)
        code, _ = self.get("/cooldown?uid=cd-old&mode=short")
        self.assertEqual(code, 200)
        self.assertEqual([sorted(e) for e in self.cooldown_file()["cd-old"]],
                         [["ip", "prefix", "target", "until"]] * 2)

    def test_cooldown_expired_entry_pruned(self):
        self.get("/register?uid=cd-e")
        self.get("/cooldown?uid=cd-e&target=2.2.2.2&mode=short")
        d = self.cooldown_file()
        for e in d["cd-e"]:
            e["until"] = time.time() - 10
        with open(self.cooldown.name, "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        self.get("/cooldown?uid=cd-e&target=3.3.3.3&mode=short")
        targets = [e["target"] for e in self.cooldown_file()["cd-e"]]
        self.assertEqual(targets, ["3.3.3.3"])


    def test_default_pick_uses_alive_file(self):
        self.write_alive(["1.1.1.1"])
        code, reg = self.get("/register?uid=sc-a")
        self.assertEqual(code, 200)
        self.assertEqual(reg["node"], "VG-JP-1.1.1.1")

    def test_global_scope_reaches_node_outside_alive_file(self):
        self.write_alive(["1.1.1.1"])
        self.get("/register?uid=sc-b")
        seen = set()
        for seed in range(20):
            self.mod.random.seed(seed)
            code, rot = self.get("/rotate?uid=sc-b&scope=global")
            self.assertEqual(code, 200)
            seen.add(rot["node"])
            if "VG-US-2.2.2.2" in seen:
                break
        self.assertIn("VG-US-2.2.2.2", seen)

    def test_scope_bogus_is_400(self):
        self.get("/register?uid=sc-c")
        self.assertEqual(self.get("/rotate?uid=sc-c&scope=bogus")[0], 400)

    def test_rotate_leaves_cooled_node_out(self):
        self.drop_alive()
        code, reg = self.get("/register?uid=sc-d")
        node = reg["node"]
        other = "VG-US-2.2.2.2" if node == "VG-JP-1.1.1.1" else "VG-JP-1.1.1.1"
        self.get("/cooldown?uid=sc-d&target=%s&mode=short" % node)
        code, rot = self.get("/rotate?uid=sc-d")
        self.assertEqual(code, 200)
        self.assertEqual(rot["node"], other)
        self.assertNotIn("warning", rot)

    def test_register_warns_when_only_alive_node_cooled(self):
        self.write_alive(["1.1.1.1"])
        self.get("/cooldown?uid=sc-e&target=VG-JP-1.1.1.1&mode=short")
        code, reg = self.get("/register?uid=sc-e")
        self.assertEqual(code, 200)
        self.assertIn("cooldown_ignored", reg["warning"])

    def test_rotate_warns_unchanged_when_one_node(self):
        self.write_alive(["1.1.1.1"])
        self.get("/register?uid=sc-f")
        code, rot = self.get("/rotate?uid=sc-f")
        self.assertEqual(code, 200)
        self.assertEqual(rot["node"], "VG-JP-1.1.1.1")
        self.assertEqual(rot["warning"], "unchanged")

    def test_rotate_combines_warnings(self):
        self.write_alive(["1.1.1.1"])
        self.get("/register?uid=sc-g")
        self.get("/cooldown?uid=sc-g&target=VG-JP-1.1.1.1&mode=short")
        rot = None
        for seed in range(20):
            self.mod.random.seed(seed)
            code, rot = self.get("/rotate?uid=sc-g")
            self.assertEqual(code, 200)
            if rot["node"] == "VG-JP-1.1.1.1":
                break
        self.assertEqual(rot["node"], "VG-JP-1.1.1.1")
        self.assertEqual(rot["warning"], "cooldown_ignored,unchanged")

    def test_missing_alive_file_uses_every_alive_node(self):
        self.drop_alive()
        self.get("/register?uid=sc-h")
        seen = set()
        for seed in range(20):
            self.mod.random.seed(seed)
            _, rot = self.get("/rotate?uid=sc-h")
            seen.add(rot["node"])
        self.assertIn("VG-US-2.2.2.2", seen)

    def test_unparsable_alive_file_uses_every_alive_node(self):
        with open(self.alive, "w", encoding="utf-8") as fh:
            fh.write("{broken")
        self.addCleanup(self.drop_alive)
        self.get("/register?uid=sc-i")
        seen = set()
        for seed in range(20):
            self.mod.random.seed(seed)
            _, rot = self.get("/rotate?uid=sc-i")
            seen.add(rot["node"])
        self.assertIn("VG-US-2.2.2.2", seen)


class RegisterApiAdvertiseTest(unittest.TestCase):
    """A host that reaches the controller on loopback but is dialed on another
    address names that address in each answer's proxy URL."""

    @classmethod
    def setUpClass(cls):
        cls.ctrl = ThreadingHTTPServer(("127.0.0.1", 0), StubController)
        threading.Thread(target=cls.ctrl.serve_forever, daemon=True).start()
        cls.state = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        cls.state.close()
        cls.cooldown = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        cls.cooldown.close()
        cls.alive = os.path.join(tempfile.mkdtemp(), "alive-nodes.json")
        vars = {"SHARED_MIHOMO_API": "http://127.0.0.1:%d" % cls.ctrl.server_address[1],
                "SHARED_MIHOMO_REG_STATE": cls.state.name,
                "SHARED_MIHOMO_COOLDOWN_STATE": cls.cooldown.name,
                "SHARED_MIHOMO_ALIVE_NODES": cls.alive,
                "SHARED_MIHOMO_ADVERTISE": "proxy.example.test"}
        old = {k: os.environ.get(k) for k in vars}
        os.environ.update(vars)
        try:
            spec = importlib.util.spec_from_file_location("register_api_advertise", REG)
            cls.mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.mod)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.H)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.ctrl.shutdown()
        os.unlink(cls.state.name)
        os.unlink(cls.cooldown.name)

    def test_register_answer_names_the_advertised_host(self):
        url = "http://127.0.0.1:%d/register?uid=adv" % self.srv.server_address[1]
        with urllib.request.urlopen(url, timeout=5) as r:
            body = json.loads(r.read())
        self.assertEqual(body["proxy"], "http://proxy.example.test:%d" % body["port"])


if __name__ == "__main__":
    unittest.main()
