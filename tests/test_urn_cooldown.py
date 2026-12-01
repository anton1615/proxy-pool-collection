import argparse
import asyncio
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URNPOOL = os.path.join(REPO, "pools", "urn-pool", "urnpool.py")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def make_hub_db(path, rows):
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE providers(client_id TEXT PRIMARY KEY,"
        " cc TEXT, city TEXT, region TEXT, tier INTEGER, bps INTEGER,"
        " first_seen REAL, last_seen REAL, last_changed REAL,"
        " sp_ewma REAL, sp_ts REAL, sp_fail INTEGER DEFAULT 0,"
        " rtt_ms REAL, exit_ip TEXT)")
    db.executemany(
        "INSERT INTO providers(client_id, cc, last_seen, sp_ewma, sp_fail, exit_ip)"
        " VALUES(?,?,?,?,?,?)", rows)
    db.commit()
    db.close()


def write_json(path, doc):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)


class UrnCooldownTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load("urnpool_cooldown", URNPOOL)

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(self._cleanup)
        self.hub_open = os.path.join(self.tmp, "hub-open.json")
        self.hub_db = os.path.join(self.tmp, "hub.sqlite")
        self.mod.HUB_OPEN = self.hub_open
        self.mod.HUB_DB = self.hub_db
        self.wrapper = self.mod.Wrapper(
            argparse.Namespace(db=os.path.join(self.tmp, "urn.sqlite"),
                               ui_token="", bind_host="127.0.0.1"))
        self.loop = asyncio.new_event_loop()

    def _cleanup(self):
        self.loop.close()
        for name in os.listdir(self.tmp):
            os.unlink(os.path.join(self.tmp, name))
        os.rmdir(self.tmp)

    def handle(self, path, **query):
        return self.loop.run_until_complete(
            self.wrapper.handle(path, {k: [v] for k, v in query.items()}))

    def add_instance(self, uid, proxy=""):
        inst = self.mod.Instance(uid=uid, public_port=21001, internal_port=31001,
                                 proxy=proxy, created_at=time.time())
        self.wrapper.store.put_instance(inst)
        self.wrapper.instances[uid] = inst
        return inst

    # --- route contract ---

    def test_cooldown_contract_table(self):
        self.add_instance("outlook", proxy="p1")
        make_hub_db(self.hub_db, [("p1", "us", time.time(), 9.0, 0, "1.2.3.4")])
        code, _, body = self.handle("/cooldown", uid="outlook", mode="short")
        self.assertEqual(code, 200)
        body = json.loads(body)
        self.assertEqual(body["target"], "1.2.3.4")
        self.assertEqual(body["cidr"], None)
        self.assertGreater(body["until"], time.time() + 3500)
        code, _, body = self.handle("/cooldown", uid="outlook", mode="long",
                                    target="p1", cidr="24")
        self.assertEqual(code, 200)
        body = json.loads(body)
        self.assertEqual((body["target"], body["cidr"]), ("p1", 24))
        self.assertGreater(body["until"], time.time() + 86300)

    def test_cooldown_errors(self):
        self.assertEqual(self.handle("/cooldown", mode="short")[0], 400)
        self.assertEqual(self.handle("/cooldown", uid="u", mode="week")[0], 400)
        self.assertEqual(self.handle("/cooldown", uid="u", mode="short", cidr="33")[0], 400)
        self.assertEqual(self.handle("/cooldown", uid="u", mode="short", cidr="x")[0], 400)

    def test_cooldown_unregistered_uid(self):
        self.assertEqual(self.handle("/cooldown", uid="ghost", target="1.1.1.1",
                                     mode="short")[0], 200)
        self.assertEqual(self.handle("/cooldown", uid="ghost", mode="short")[0], 404)

    def test_cooldown_country_placed_uid_needs_target(self):
        self.add_instance("ctry", proxy="")
        self.assertEqual(self.handle("/cooldown", uid="ctry", mode="short")[0], 400)
        self.assertEqual(self.handle("/cooldown", uid="ctry", mode="short",
                                     target="1.1.1.1")[0], 200)

    def test_cooldown_survives_store_reopen(self):
        self.add_instance("keep", proxy="p1")
        self.handle("/cooldown", uid="keep", mode="long", target="9.9.9.9")
        store = self.mod.Store(os.path.join(self.tmp, "urn.sqlite"))
        entries = store.cooldowns("keep")
        self.assertEqual([e["target"] for e in entries], ["9.9.9.9"])

    def test_cooldown_survives_delete(self):
        self.add_instance("gone", proxy="p1")
        self.handle("/cooldown", uid="gone", mode="short", target="9.9.9.9")
        self.loop.run_until_complete(self.wrapper.delete_instance("gone"))
        self.assertEqual([e["target"] for e in self.wrapper.store.cooldowns("gone")],
                         ["9.9.9.9"])

    def test_cooldown_expiry(self):
        self.wrapper.store.put_cooldown("u", "9.9.9.9", None, None, time.time() - 1)
        self.assertEqual(self.wrapper.store.cooldowns("u"), [])

    # --- pick: cooldown filter, global scope, dedupe ---

    def open_set(self, providers):
        write_json(self.hub_open, {"updated_at": time.time(), "providers": providers})

    def test_pick_leaves_shared_exit_ip_groups_out(self):
        self.open_set([
            {"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p2", "sp": 8.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p3", "sp": 7.0, "fail": 0, "ip": "2.2.2.2"},
        ])
        self.wrapper.store.put_cooldown("u", "1.1.1.1", "1.1.1.1", None, time.time() + 600)
        picks = {self.wrapper.pick_provider("u")[0] for _ in range(20)}
        self.assertEqual(picks, {"p3"})

    def test_pick_provider_id_target_removes_one_provider(self):
        self.open_set([
            {"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p2", "sp": 8.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p3", "sp": 7.0, "fail": 0, "ip": "2.2.2.2"},
        ])
        self.wrapper.store.put_cooldown("u", "p1", "1.1.1.1", None, time.time() + 600)
        seen = set()
        for _ in range(40):
            seen.add(self.wrapper.pick_provider("u")[0])
        self.assertNotIn("p1", seen)
        self.assertIn("p2", seen)
        self.assertIn("p3", seen)

    def test_every_candidate_cooled_warns(self):
        self.open_set([{"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"}])
        self.wrapper.store.put_cooldown("u", "p1", "1.1.1.1", None, time.time() + 600)
        pid, warn = self.wrapper.pick_provider("u")
        self.assertEqual(pid, "p1")
        self.assertEqual(warn, "cooldown_ignored")

    def test_global_scope_reaches_the_hub_table(self):
        self.open_set([
            {"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p2", "sp": 8.0, "fail": 0, "ip": "1.1.1.1"},
        ])
        now = time.time()
        make_hub_db(self.hub_db, [
            ("p1", "us", now, 9.0, 0, "1.1.1.1"),
            ("p2", "us", now, 8.0, 0, "1.1.1.1"),
            ("z1", "us", now, 8.5, 0, "2.2.2.2"),
            ("d1", "us", now, 7.0, 5, "3.3.3.3"),
            ("old", "us", now - 200000, 7.0, 0, "4.4.4.4"),
        ])
        ips = set()
        for _ in range(40):
            pid, _warn = self.wrapper.pick_provider("u", scope="global")
            ips.add(pid)
        self.assertIn("z1", ips)
        self.assertNotIn("d1", ips)
        self.assertNotIn("old", ips)

    def test_global_scope_falls_back_without_hub_db(self):
        self.open_set([{"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"}])
        pid, warn = self.wrapper.pick_provider("u", scope="global")
        self.assertEqual(pid, "p1")

    def test_location_fallback_groups_by_hub_exit_ip(self):
        # no hub-open: the location-list fallback must group by hub.sqlite's exit IP
        make_hub_db(self.hub_db, [
            ("a", "us", time.time(), 9.0, 0, "5.5.5.5"),
            ("b", "us", time.time(), 8.0, 0, "5.5.5.5"),
            ("c", "us", time.time(), 7.0, 0, "6.6.6.6"),
        ])
        self.wrapper.location_list = lambda max_age=600.0: [
            {"name": "us", "code": "us", "type": "country", "providers": 3}]
        self.wrapper.provider_list = lambda country="us", limit=600, max_age=600.0: [
            {"id": "a", "tier": 1, "bps": 1, "city": "", "region": ""},
            {"id": "b", "tier": 1, "bps": 1, "city": "", "region": ""},
            {"id": "c", "tier": 1, "bps": 1, "city": "", "region": ""},
        ]
        self.wrapper.store.put_cooldown("u", "5.5.5.5", "5.5.5.5", None, time.time() + 600)
        picks = {self.wrapper.pick_provider("u")[0] for _ in range(20)}
        self.assertEqual(picks, {"c"})

    # --- rotate and register warnings ---

    def test_rotate_reports_combined_warning(self):
        self.open_set([{"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"}])
        inst = self.add_instance("outlook", proxy="p1")
        self.wrapper.store.put_cooldown("outlook", "p1", "1.1.1.1", None, time.time() + 600)

        async def fake_rotate(uid, country="", proxy="", account_retry=True):
            inst.country, inst.proxy = country, proxy
            return True

        self.wrapper.rotate_upstream = fake_rotate
        self.wrapper.exit_alive = lambda inst: True
        code, _, body = self.handle("/rotate", uid="outlook")
        self.assertEqual(code, 200)
        body = json.loads(body)
        self.assertEqual(body["warning"], "cooldown_ignored,unchanged")

    def test_rotate_restores_with_unchanged_when_picks_fail(self):
        self.open_set([{"id": "q1", "sp": 9.0, "fail": 0, "ip": "2.2.2.2"}])
        inst = self.add_instance("outlook", proxy="p1")

        async def fake_rotate(uid, country="", proxy="", account_retry=True):
            inst.country, inst.proxy = country, proxy
            return True

        self.wrapper.rotate_upstream = fake_rotate
        self.wrapper.exit_alive = lambda inst: False
        code, _, body = self.handle("/rotate", uid="outlook")
        self.assertEqual(code, 200)
        body = json.loads(body)
        self.assertEqual(inst.proxy, "p1")
        self.assertEqual(body["warning"], "unchanged")

    def test_rotate_scope_bogus(self):
        self.add_instance("outlook", proxy="p1")
        self.assertEqual(self.handle("/rotate", uid="outlook", scope="bogus")[0], 400)

    def test_register_pins_filtered_provider(self):
        self.open_set([
            {"id": "p1", "sp": 9.0, "fail": 0, "ip": "1.1.1.1"},
            {"id": "p2", "sp": 8.0, "fail": 0, "ip": "2.2.2.2"},
        ])
        created = {}

        async def fake_create(uid, country="", proxy=""):
            created.update(uid=uid, country=country, proxy=proxy)
            inst = self.mod.Instance(uid=uid, public_port=21002, internal_port=31002,
                                     country=country, proxy=proxy, created_at=time.time())
            self.wrapper.store.put_instance(inst)
            self.wrapper.instances[uid] = inst
            return inst

        self.wrapper.create_instance = fake_create
        self.wrapper.store.put_cooldown("fresh", "p1", "1.1.1.1", None, time.time() + 600)
        code, _, body = self.handle("/register", uid="fresh")
        self.assertEqual(code, 200)
        self.assertEqual(created["proxy"], "p2")
        self.assertNotIn("warning", json.loads(body))


if __name__ == "__main__":
    unittest.main()
