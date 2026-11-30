"""Event-driven recovery for the foxyvpn-pool wrapper.

A backend that exits must be replaced immediately (not at the next poll
tick), with the freshest usable tokens, under a per-instance swap lock.
"""

import asyncio
import os
import textwrap
import time
import unittest

from tests.test_foxyvpn_wrapper_observability import (
    Harness, LISTENING_BACKEND, free_port, read_events)

CRASH_ONCE_BACKEND = textwrap.dedent("""\
    import os, socket, sys, time
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crashed.once")
    if not os.path.exists(flag):
        open(flag, "w").close()
        time.sleep(0.2)
        print("proxy pass renewal blocked for 120s, exiting", file=sys.stderr, flush=True)
        sys.exit(1)
    i = sys.argv.index("--listen")
    host, port = sys.argv[i + 1].rsplit(":", 1)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, int(port)))
    s.listen(8)
    time.sleep(30)
""")

ALWAYS_CRASH_BACKEND = textwrap.dedent("""\
    import sys, time
    time.sleep(0.15)
    print("proxy pass renewal blocked for 120s, exiting", file=sys.stderr, flush=True)
    sys.exit(1)
""")


class RecoveryHarness:
    def __init__(self, case, backend_source):
        import tempfile
        case._tmp = tempfile.TemporaryDirectory()
        case.addCleanup(case._tmp.cleanup)
        self.h = Harness(case._tmp.name, backend_source)
        case.addCleanup(self.h.wrapper.store.db.close)
        self.w = self.h.w
        self.wrapper = self.h.wrapper
        self.w.RECOVERY_BACKOFF = (0.0, 0.6, 0.6, 0.6)
        self.w.RECOVERY_STABLE_SECONDS = 0.6
        self.w.BACKEND_READY_TIMEOUT = 0.4
        self._tasks = []
        case.addAsyncCleanup(self.stop)

        async def no_probe(account):   # no FxA traffic in unit tests
            return None
        self.wrapper.probe_account = no_probe

    def watch(self):
        task = asyncio.create_task(self.wrapper.watch_backends())
        self._tasks.append(task)
        return task

    def seed_free(self, tokens):
        path = self.wrapper.args.pool
        existing = []
        try:
            with open(path, encoding="utf-8") as fh:
                existing = [line.strip() for line in fh if line.strip()]
        except OSError:
            pass
        with open(path, "w", encoding="utf-8") as fh:
            for token in existing + [t for t in tokens if t not in existing]:
                fh.write(token + "\n")
        self.wrapper.refresh_accounts()
        for token in tokens:
            self.wrapper.store.set_account_state(token, "free")

    def instance(self, uid="client-a", tokens=("t1", "t2", "t3", "t4", "t5")):
        self.seed_free(tokens)
        inst = self.w.Instance(uid=uid, public_port=20000, internal_port=free_port())
        for token in tokens:
            self.wrapper.store.set_account_state(token, "assigned", uid)
        inst.tokens = list(tokens)
        inst.backend = self.wrapper.spawn_backend(inst, inst.tokens, inst.internal_port, why="test")
        self.wrapper.instances[uid] = inst
        self.wrapper.store.put_instance(inst)
        return inst

    def spawns(self, why=None):
        events = [e for e in read_events(self.h.events_path) if e["ev"] == "spawn"]
        return [e for e in events if why is None or e["why"] == why]

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        for inst in list(self.wrapper.instances.values()):
            if inst.backend is not None:
                inst.backend.stop()


class ExitRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_exit_is_replaced_without_waiting_for_the_tick(self):
        r = RecoveryHarness(self, CRASH_ONCE_BACKEND)
        inst = r.instance()
        r.watch()
        started = time.monotonic()
        while time.monotonic() - started < 5:
            recovered = r.spawns("recover")
            if recovered and inst.backend.alive():
                break
            await asyncio.sleep(0.05)
        else:
            self.fail("no recovery spawn within 5s")
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(len(r.spawns("recover")), 1, "one crash, one replacement")
        self.assertTrue(inst.backend.alive())

    async def test_repeated_exits_back_off(self):
        r = RecoveryHarness(self, ALWAYS_CRASH_BACKEND)
        r.instance()
        r.watch()
        observed = []
        started = time.monotonic()
        while time.monotonic() - started < 3.0:
            n = len(r.spawns("recover"))
            if n > len(observed):
                observed.extend([time.monotonic() - started] * (n - len(observed)))
            await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(observed), 2, "recovery must retry after an exit")
        # second rung is 0.6s; a 0s ladder would retry every ~0.3s
        self.assertGreaterEqual(observed[1] - observed[0], 0.5)

    async def test_replaced_instance_is_not_touched(self):
        r = RecoveryHarness(self, CRASH_ONCE_BACKEND)
        inst = r.instance()
        r.wrapper.schedule_recovery(inst)      # task queues, has not run yet
        replacement = r.wrapper.spawn_backend(
            inst, inst.tokens, free_port(), why="rotate")
        inst.backend = replacement
        await asyncio.sleep(1.0)
        self.assertEqual(r.spawns("recover"), [])
        self.assertTrue(inst.backend.alive())

    async def test_deleted_instance_is_not_resurrected(self):
        r = RecoveryHarness(self, CRASH_ONCE_BACKEND)
        inst = r.instance()
        r.wrapper.schedule_recovery(inst)
        r.wrapper.instances.pop(inst.uid)
        await asyncio.sleep(1.0)
        self.assertEqual(r.spawns("recover"), [])
        self.assertNotIn(inst.uid, r.wrapper.instances)


class TokenRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_dead_tokens_are_replaced_before_respawn(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free([f"f{i}" for i in range(1, 9)])
        inst = r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        r.wrapper.store.set_account_state("t4", "dead")
        tokens, fresh, degraded = await r.wrapper.refresh_instance_tokens(inst)
        self.assertEqual(len(tokens), 5)
        self.assertEqual(sorted(t for t in tokens if t in ("t1", "t3", "t5")),
                         ["t1", "t3", "t5"])
        self.assertEqual(len(fresh), 2)
        self.assertFalse(degraded)
        accounts = {a.token: a for a in r.wrapper.store.accounts()}
        for token in fresh:
            self.assertEqual((accounts[token].state, accounts[token].assigned_to),
                             ("assigned", inst.uid))

    async def test_empty_free_pool_degrades_but_respawns(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        tokens, fresh, degraded = await r.wrapper.refresh_instance_tokens(inst)
        self.assertTrue(degraded)
        self.assertEqual(fresh, [])
        self.assertEqual(len(tokens), 4)       # survivors still serve

    async def test_failed_swap_returns_fresh_tokens_to_free(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free(["f1", "f2"])
        inst = r.instance(tokens=("t1", "t2", "t3"))
        r.wrapper.store.set_account_state("t2", "dead")

        async def failing_swap(inst_, tokens_, port_, why=""):
            return None
        r.wrapper._swap_backend_locked = failing_swap
        inst.backend.stop()
        ok, _ = await r.wrapper._recover_once(inst)
        self.assertFalse(ok)
        accounts = {a.token: a for a in r.wrapper.store.accounts()}
        self.assertEqual(accounts["f1"].state, "free")
        self.assertEqual(accounts["f2"].state, "free")


class SwapLockTest(unittest.IsolatedAsyncioTestCase):
    async def test_lock_serializes_and_does_not_deadlock(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = r.instance()
        r.wrapper.store.set_account_state("t2", "dead")

        async def work():
            port = free_port()
            return await r.wrapper.swap_backend(inst, [t for t in inst.tokens if t != "t2"],
                                                port, why="rotate")

        lock = r.wrapper.swap_lock(inst.uid)
        await lock.acquire()
        task = asyncio.create_task(work())
        await asyncio.sleep(0.15)
        self.assertFalse(task.done(), "swap must wait for the instance lock")
        lock.release()
        replaced = await asyncio.wait_for(task, 5)
        self.assertIsNotNone(replaced)
        self.assertTrue(inst.backend.alive())

    async def test_recover_once_completes_under_its_lock(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        inst.backend.stop()
        ok = await asyncio.wait_for(r.wrapper._recover_once(inst), 5)
        self.assertTrue(ok)
        self.assertEqual(len(inst.tokens), 4)   # no free accounts: survivors only
