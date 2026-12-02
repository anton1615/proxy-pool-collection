import importlib.util
import json
import os
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MOD = os.path.join(REPO, "webui", "gateway", "vpngate.py")


def load():
    spec = importlib.util.spec_from_file_location("gateway_vpngate", MOD)
    module = importlib.util.module_from_spec(spec)
    sys.modules["gateway_vpngate"] = module
    spec.loader.exec_module(module)
    return module


TPL = {"cipher": "AES-128-CBC", "auth": "SHA1", "mtu": 1100, "ping": 10,
       "ca": "CA_PEM", "cert": "CERT_PEM", "key": "KEY_PEM"}

NODES = [
    {"ip": "1.1.1.1", "p": 443, "k": "t", "cc": "JP", "r": 10, "sc": 90,
     "pi": 20, "sp": 5.0, "f": "00", "u": 1},
    {"ip": "2.2.2.2", "p": 1194, "k": "u", "cc": "JP", "r": 20, "sc": 80,
     "pi": 10, "sp": 50.0, "f": "00"},
    {"ip": "3.3.3.3", "p": 443, "k": "u", "cc": "JP", "r": 30, "sc": 70,
     "pi": None, "sp": None},
    {"ip": "4.4.4.4", "p": 443, "k": "t", "cc": "US", "r": 40, "sc": 60,
     "pi": 30, "sp": 10.0},
]


class VPNGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load()

    def ips(self, nodes):
        return [n["ip"] for n in nodes]

    def test_ae8_country_and_speed_floor(self):
        out = self.mod.select(NODES, {"cc": "JP", "n": "5", "min": "20"})
        self.assertEqual(self.ips(out), ["2.2.2.2", "3.3.3.3"],
                         "the measured 50 Mbps node and the unmeasured node pass;"
                         " the 5 Mbps node fails")

    def test_min_speed_filters_measured_nodes_only(self):
        out = self.mod.select(NODES, {"cc": "JP", "n": "5", "min": "40"})
        self.assertEqual(self.ips(out), ["2.2.2.2", "3.3.3.3"])

    def test_ae12_clean_and_maxrisk(self):
        nodes = [
            {"ip": "1.1.1.1", "p": 443, "k": "u", "cc": "JP", "r": 10, "f": "10", "sc": 90},
            {"ip": "2.2.2.2", "p": 443, "k": "u", "cc": "JP", "f": "00", "sc": 80},
            {"ip": "3.3.3.3", "p": 443, "k": "u", "cc": "JP", "r": 70, "f": "00", "sc": 70},
            {"ip": "4.4.4.4", "p": 443, "k": "u", "cc": "JP", "r": 20, "f": "00", "sc": 60},
        ]
        out = self.mod.select(nodes, {"cc": "JP", "clean": "1"})
        self.assertEqual(self.ips(out), ["4.4.4.4"],
                         "hosting flag, unknown risk, and low purity are dropped")
        out = self.mod.select(nodes, {"cc": "JP", "maxrisk": "20"})
        self.assertEqual(self.ips(out), ["1.1.1.1", "4.4.4.4"])

    def test_usable_keeps_long_connection_verified_only(self):
        out = self.mod.select(NODES, {"cc": "JP", "usable": "1"})
        self.assertEqual(self.ips(out), ["1.1.1.1"])

    def test_sort_orders(self):
        def order(sort):
            return self.ips(self.mod.select(NODES, {"sort": sort}))
        self.assertEqual(order("score"), ["1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"])
        self.assertEqual(order("clean"), ["1.1.1.1", "2.2.2.2", "3.3.3.3", "4.4.4.4"])
        self.assertEqual(order("ping"), ["2.2.2.2", "1.1.1.1", "4.4.4.4", "3.3.3.3"],
                         "the unknown ping sorts last")
        self.assertEqual(order("speed"), ["2.2.2.2", "4.4.4.4", "1.1.1.1", "3.3.3.3"],
                         "the unknown speed sorts last")
        self.assertEqual(order("nothing"), order("score"))

    def test_first_node_per_exit_ip_wins(self):
        nodes = [
            {"ip": "9.9.9.9", "p": 443, "k": "u", "cc": "JP", "sc": 10, "r": 1},
            {"ip": "9.9.9.9", "p": 1194, "k": "t", "cc": "JP", "sc": 99, "r": 1},
        ]
        out = self.mod.select(nodes, {})
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["sc"], 99, "the higher score survives the dedupe")

    def test_proto_country_and_gp_drop(self):
        nodes = NODES + [{"ip": "5.5.5.5", "p": 443, "k": "g", "cc": "JP",
                          "r": 1, "sc": 99}]
        out = self.mod.select(nodes, {"cc": "JP", "proto": "tcp"})
        self.assertEqual(self.ips(out), ["1.1.1.1"])
        out = self.mod.select(nodes, {"cc": "JP"})
        self.assertNotIn("5.5.5.5", self.ips(out), "a guest node is never emitted")

    def test_name_names_the_select_group(self):
        text = self.mod.render(NODES[:1], TPL, {"name": "Home"}, ["# h"])
        self.assertIn('  - name: "Home"', text)
        self.assertIn('  - "MATCH,Home"', text)

    def test_name_is_capped(self):
        text = self.mod.render(NODES[:1], TPL, {"name": "x" * 60}, ["# h"])
        self.assertIn('"%s"' % ("x" * 40), text)
        self.assertNotIn("x" * 41, text)

    def test_name_that_would_break_the_document_answers_the_default(self):
        for bad in ('a,b', 'q"uote', "back\\slash", "two\nlines"):
            text = self.mod.render(NODES[:1], TPL, {"name": bad}, ["# h"])
            self.assertIn('  - name: "VPNGate"', text, repr(bad))
            self.assertIn('  - "MATCH,VPNGate"', text, repr(bad))

    def test_n_bounds(self):
        self.assertEqual(len(self.mod.select(NODES, {"n": "0"})), 1)
        self.assertEqual(len(self.mod.select(NODES, {"n": "5000"})), len(NODES))

    def test_document_is_pinned(self):
        header = ["# test header one", "# test header two"]
        text = self.mod.render(NODES[:2], TPL, {}, header)
        expected = """# test header one
# test header two
mixed-port: 7890
allow-lan: false
bind-address: "*"
mode: rule
log-level: info
ipv6: false
unified-delay: true
tcp-concurrent: true
find-process-mode: off
proxies:
  - name: "VG-JP-1.1.1.1"
    type: openvpn
    server: 1.1.1.1
    port: 443
    proto: tcp
    udp: true
    cipher: AES-128-CBC
    auth: SHA1
    ca: |
      CA_PEM
    cert: |
      CERT_PEM
    key: |
      KEY_PEM
    mtu: 1100
    ping: 10
  - name: "VG-JP-2.2.2.2"
    type: openvpn
    server: 2.2.2.2
    port: 1194
    proto: udp
    udp: true
    cipher: AES-128-CBC
    auth: SHA1
    ca: |
      CA_PEM
    cert: |
      CERT_PEM
    key: |
      KEY_PEM
    mtu: 1100
    ping: 10
proxy-groups:
  - name: "VPNGate-Auto"
    type: url-test
    url: "http://www.gstatic.com/generate_204"
    interval: 300
    tolerance: 120
    proxies:
      - "VG-JP-1.1.1.1"
      - "VG-JP-2.2.2.2"
  - name: "VPNGate"
    type: select
    proxies:
      - "VPNGate-Auto"
      - "VG-JP-1.1.1.1"
      - "VG-JP-2.2.2.2"
      - "DIRECT"
rules:
  - "GEOIP,LAN,DIRECT,no-resolve"
  - "GEOIP,CN,DIRECT"
  - "MATCH,VPNGate"
"""
        self.assertEqual(text, expected)

    def test_build_kinds_and_header(self):
        with tempfile.TemporaryDirectory() as d:
            nodes_path = os.path.join(d, "hub-nodes.json")
            tpl_path = os.path.join(d, "tpl.json")
            with open(nodes_path, "w") as fh:
                json.dump({"nodes": NODES}, fh)
            with open(tpl_path, "w") as fh:
                json.dump(TPL, fh)
            cfg = {"vpngate_nodes": nodes_path,
                   "vpngate_ovpn_template": tpl_path,
                   "public_host": "gateway.test"}
            kind, text = self.mod.build(cfg, {})
            self.assertEqual(kind, self.mod.DOCUMENT)
            lines = text.splitlines()
            self.assertIn("gateway.test", lines[0])
            self.assertRegex(lines[1], r"^# hub publish file written \d{4}-\d\d-\d\dT")
            kind, text = self.mod.build(cfg, {"cc": "ZZ"})
            self.assertEqual((kind, text), (self.mod.EMPTY_FILTER, ""))
            os.unlink(nodes_path)
            kind, text = self.mod.build(cfg, {})
            self.assertEqual((kind, text), (self.mod.PUBLISH_UNAVAILABLE, ""))
            with open(nodes_path, "w") as fh:
                fh.write("{broken")
            kind, _ = self.mod.build(cfg, {})
            self.assertEqual(kind, self.mod.PUBLISH_UNAVAILABLE)
            with open(nodes_path, "w") as fh:
                json.dump({"nodes": []}, fh)
            kind, _ = self.mod.build(cfg, {})
            self.assertEqual(kind, self.mod.PUBLISH_UNAVAILABLE)
            with open(nodes_path, "w") as fh:
                json.dump({"nodes": NODES}, fh)
            os.unlink(tpl_path)
            kind, _ = self.mod.build(cfg, {})
            self.assertEqual(kind, self.mod.PUBLISH_UNAVAILABLE)


if __name__ == "__main__":
    unittest.main()
