import os
import re
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(REPO, "webui", "ipv.html")


class IpvUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(UI, encoding="utf-8") as f:
            cls.src = f.read()

    def test_script_syntax(self):
        js = re.search(r"<script>(.*?)</script>", self.src, re.S).group(1)
        p = "/tmp/ppc-ipv-ui.js"
        with open(p, "w") as f:
            f.write(js)
        r = subprocess.run(["node", "--check", p], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_read_only_plus_lifecycle(self):
        self.assertIn("api/status", self.src)
        self.assertIn("api/register", self.src)
        self.assertIn("api/delete", self.src)
        self.assertIn("api/rotate", self.src)
        self.assertIn("api/sub", self.src)
        self.assertNotIn("<select", self.src)

    def test_relative_base_convention(self):
        self.assertIn("const BASE = location.pathname", self.src)
        self.assertIn('BASE + "api/status"', self.src)

    def test_quota_and_usage_are_shown(self):
        self.assertIn("quota_left_mb", self.src)
        self.assertIn("本機用量", self.src)
        self.assertIn("換過帳號", self.src)


if __name__ == "__main__":
    unittest.main()