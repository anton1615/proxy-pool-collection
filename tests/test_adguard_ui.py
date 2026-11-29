import os
import re
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "pools", "adguard-pool"))

import adguardpool  # noqa: E402


class AdguardUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = adguardpool.UI_HTML

    def test_script_syntax(self):
        js = re.search(r"<script>(.*?)</script>", self.src, re.S).group(1)
        path = "/tmp/ppc-adguard-ui.js"
        with open(path, "w") as handle:
            handle.write(js)
        run = subprocess.run(["node", "--check", path], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_relative_base_and_lifecycle_controls(self):
        self.assertIn("const BASE = location.pathname", self.src)
        self.assertIn('BASE + "status"', self.src)
        self.assertIn('BASE + "rotate?uid="', self.src)
        self.assertIn("換節點", self.src)

    def test_quota_and_status_are_shown(self):
        for token in ("額度已用 / 上限", "剩餘", "上一個帳號", "state_label"):
            self.assertIn(token, self.src)

    def test_state_classes_are_rendered(self):
        for rule in (".ok .dot", ".warn .dot", ".err .dot"):
            self.assertIn(rule, self.src)
        self.assertIn('el.className = "card " + c.state', self.src)

    def test_empty_state_is_rendered(self):
        self.assertIn("尚無節點", self.src)
        self.assertIn('className = "empty"', self.src)

    def test_no_country_picker(self):
        self.assertNotIn("<select", self.src)


class AdguardStatusLabelTest(unittest.TestCase):
    """state_label 由 pool 產生；四種狀態都要有對應字串。"""

    def _pool(self):
        import tempfile
        directory = tempfile.mkdtemp(prefix="agui-")
        pool = adguardpool.Pool(state_path=os.path.join(directory, "state.json"),
                                ledger=os.path.join(directory, "ledger.jsonl"),
                                node_table="", front_base=0)
        pool.accounts = {
            "a@x.test": {"email": "a@x.test", "user": "u", "secret": "p",
                         "address": "2001:db8::1", "sni": "f", "cap": 400,
                         "used": 0, "state": "bound", "bound_uid": ""},
        }
        pool.nodes = [{"address": "2001:db8::1", "sni": "f"}]
        pool.clients = {"laptop": {"uid": "laptop", "port": 22000,
                                   "email": "a@x.test", "node": pool.nodes[0],
                                   "previous": "", "history": []}}
        return pool

    def test_labels_cover_every_state(self):
        pool = self._pool()
        pool.relays = {"laptop": object()}
        self.assertEqual(pool._state_of("laptop", pool.accounts["a@x.test"])[1], "服務中")
        pool.accounts["a@x.test"]["used"] = 400
        self.assertEqual(pool._state_of("laptop", pool.accounts["a@x.test"])[1], "額度將盡")
        pool.accounts["a@x.test"]["state"] = "dead"
        self.assertEqual(pool._state_of("laptop", pool.accounts["a@x.test"])[1], "帳號失效")
        pool.relays = {}
        state, label = pool._state_of("laptop", pool.accounts["a@x.test"])
        self.assertEqual((state, label), ("muted", "尚未服務"))


if __name__ == "__main__":
    unittest.main()
