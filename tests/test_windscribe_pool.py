import importlib.util
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WSPOOL = os.path.join(REPO, "pools", "windscribe-pool", "wspool.py")


def load(name="wspool_bind"):
    spec = importlib.util.spec_from_file_location(name, WSPOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class WindscribeBindTest(unittest.TestCase):
    def test_api_bind_defaults_to_the_data_plane_bind(self):
        old = os.environ.pop("API_BIND_HOST", None)
        try:
            mod = load("wspool_bind_plain")
        finally:
            if old is not None:
                os.environ["API_BIND_HOST"] = old
        self.assertEqual(mod.API_BIND_HOST, mod.BIND_HOST)

    def test_api_bind_env_override_keeps_the_front_bind(self):
        before = load().BIND_HOST
        old = os.environ.get("API_BIND_HOST")
        os.environ["API_BIND_HOST"] = "127.0.0.1"
        try:
            mod = load("wspool_bind_override")
        finally:
            if old is None:
                os.environ.pop("API_BIND_HOST", None)
            else:
                os.environ["API_BIND_HOST"] = old
        self.assertEqual(mod.API_BIND_HOST, "127.0.0.1")
        self.assertEqual(mod.BIND_HOST, before,
                         "the front bind does not follow the API bind")


if __name__ == "__main__":
    unittest.main()
