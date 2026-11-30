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

CRASH_TWICE_BACKEND = textwrap.dedent("""\
    import os, socket, sys, time
    flag = os.path.join(os.path.dirname(os.path.abspath(__file__)), "launches")
    n = int(open(flag).read() or 0) if os.path.exists(flag) else 0
    open(flag, "w").write(str(n + 1))
    if n < 2:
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

SLEEP_ONLY_BACKEND = textwrap.dedent("""\
    import time
    time.sleep(30)
""")

SELFDESTRUCT_BACKEND = textwrap.dedent("""\
    import socket, sys, time
    i = sys.argv.index("--listen")
    host, port = sys.argv[i + 1].rsplit(":", 1)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, int(port)))
    s.listen(8)
    time.sleep(0.5)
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
        self.w.RECOVERY_BACKOFF = (0.6, 0.6, 0.6)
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

    async def instance(self, uid="client-a", tokens=("t1", "t2", "t3", "t4", "t5")):
        self.seed_free(tokens)
        inst = self.w.Instance(uid=uid, public_port=free_port(), internal_port=free_port())
        for token in tokens:
            self.wrapper.store.set_account_state(token, "assigned", uid)
        inst.tokens = list(tokens)
        front = self.w.Front("127.0.0.1", inst.public_port, uid)
        await front.start()
        inst.front = front
        self._tasks.append(asyncio.create_task(self._noop()))
        inst.backend = self.wrapper.spawn_backend(inst, inst.tokens, inst.internal_port, why="test")
        self.wrapper.instances[uid] = inst
        self.wrapper.store.put_instance(inst)
        return inst

    async def _noop(self):
        return None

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
        inst = await r.instance()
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
        # the public port follows the replacement, so connected clients keep a
        # working listener instead of the dead backend
        self.assertEqual(inst.front.backend, ("127.0.0.1", inst.internal_port))

    async def test_repeated_exits_back_off(self):
        r = RecoveryHarness(self, ALWAYS_CRASH_BACKEND)
        await r.instance()
        r.watch()
        observed = []
        started = time.monotonic()
        while time.monotonic() - started < 3.0:
            n = len(r.spawns("recover"))
            if n > len(observed):
                observed.extend([time.monotonic() - started] * (n - len(observed)))
            await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(observed), 4, "recovery must retry after a failed attempt")
        # one attempt retries a start death at once (START_ATTEMPTS spawns in a
        # row); the 0.6s rung separates attempts, so the next one waits for it
        rung = r.w.START_ATTEMPTS
        self.assertGreaterEqual(observed[rung] - observed[rung - 1], 0.5)

    async def test_replaced_instance_is_not_touched(self):
        r = RecoveryHarness(self, CRASH_ONCE_BACKEND)
        inst = await r.instance()
        deadline = time.monotonic() + 5      # let the original take the crash branch
        while inst.backend.alive():
            if time.monotonic() > deadline:
                self.fail("fake backend never crashed")
            await asyncio.sleep(0.02)
        r.wrapper.schedule_recovery(inst)      # task queues, has not run yet
        inst.backend = r.wrapper.spawn_backend(
            inst, inst.tokens, free_port(), why="rotate")
        await asyncio.sleep(1.0)
        self.assertEqual(r.spawns("recover"), [])
        self.assertTrue(inst.backend.alive())

    async def test_exit_inside_the_backoff_rung_is_retried(self):
        r = RecoveryHarness(self, SELFDESTRUCT_BACKEND)
        await r.instance()
        r.watch()
        observed = []
        started = time.monotonic()
        while time.monotonic() - started < 4.0:
            n = len(r.spawns("recover"))
            if n > len(observed):
                observed.extend([time.monotonic() - started] * (n - len(observed)))
            await asyncio.sleep(0.05)
        self.assertGreaterEqual(len(observed), 2, "a replacement that dies must be retried")
        self.assertGreaterEqual(observed[1] - observed[0], 0.5)   # second rung, not 0 s
        events = [e for e in read_events(r.h.events_path) if e["ev"] == "recovery"]
        self.assertGreaterEqual(max(e["attempt"] for e in events), 2)

    async def test_recovery_exception_is_evented_and_retried(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = await r.instance()
        inst.backend.stop()
        state = {"attempts": 0, "next_at": 0.0, "task": None}
        calls = {"n": 0}

        async def boom(inst_):
            calls["n"] += 1
            raise OSError(28, "No space left on device")
        r.wrapper._recover_once = boom
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(r.wrapper._recover(inst, state), 0.5)
        recovered = [e for e in read_events(r.h.events_path) if e["ev"] == "recovery"]
        self.assertTrue(recovered)
        self.assertFalse(recovered[0]["ok"])
        self.assertGreaterEqual(calls["n"], 1)

    async def test_deleted_instance_is_not_resurrected(self):
        r = RecoveryHarness(self, CRASH_ONCE_BACKEND)
        inst = await r.instance()
        inst.backend.stop()                    # the exit that schedules recovery
        r.wrapper.schedule_recovery(inst)
        r.wrapper.instances.pop(inst.uid)
        await asyncio.sleep(1.0)
        self.assertEqual(r.spawns("recover"), [])
        self.assertNotIn(inst.uid, r.wrapper.instances)

    async def test_start_death_is_retried_on_a_fresh_port_within_the_attempt(self):
        r = RecoveryHarness(self, CRASH_TWICE_BACKEND)
        inst = await r.instance()          # launch 1 dies: the exit that schedules recovery
        r.watch()
        started = time.monotonic()
        while (len(r.spawns("recover")) < 2 or inst.backend.why != "recover"
               or not inst.backend.alive()):
            if time.monotonic() - started > 5:
                self.fail("no live replacement within 5s")
            await asyncio.sleep(0.05)
        self.assertLess(time.monotonic() - started, 3.0)
        ports = [e["port"] for e in r.spawns("recover")]
        self.assertNotEqual(ports[0], ports[1], "a dead start must not reuse its port")
        self.assertEqual(inst.backend.port, ports[1])
        self.assertEqual(inst.front.backend, ("127.0.0.1", ports[1]))
        recovered = [e for e in read_events(r.h.events_path) if e["ev"] == "recovery"]
        self.assertEqual([(e["attempt"], e["ok"]) for e in recovered], [(1, True)],
                         "the second spawn belongs to the first attempt, no backoff rung")

    async def test_taken_ports_are_skipped_before_spawning(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = await r.instance()
        servers = []
        for _ in range(10):             # a free pair of consecutive ports
            taken = free_port()
            try:
                for port in (taken, taken + 1):
                    servers.append(await asyncio.start_server(
                        lambda reader, writer: writer.close(), "127.0.0.1", port))
                break
            except OSError:
                for server in servers:
                    server.close()
                servers = []
        else:
            self.fail("no free pair of consecutive ports")
        r.wrapper.store.db.execute(
            "INSERT INTO meta(key,value) VALUES('internal_port',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(taken),))
        r.wrapper.store.db.commit()
        try:
            self.assertTrue(await r.wrapper.rotate_upstream(inst.uid, "JP"))
        finally:
            for server in servers:
                server.close()
            for server in servers:
                await server.wait_closed()
        spawned = [e["port"] for e in r.spawns("rotate_upstream")]
        self.assertNotIn(taken, spawned)
        self.assertNotIn(taken + 1, spawned)
        self.assertEqual(inst.backend.port, taken + 2)
        self.assertEqual(inst.front.backend, ("127.0.0.1", taken + 2))
        self.assertTrue(inst.backend.alive())

    @unittest.skipUnless(os.path.exists("/proc/net/tcp"), "needs Linux /proc")
    async def test_a_foreign_listener_on_the_port_is_not_ready(self):
        r = RecoveryHarness(self, SLEEP_ONLY_BACKEND)   # never binds anything
        inst = await r.instance()
        taken = free_port()
        server = await asyncio.start_server(lambda reader, writer: writer.close(), "127.0.0.1", taken)
        backend = r.wrapper.spawn_backend(inst, inst.tokens, taken, why="test")
        try:
            self.assertFalse(await r.wrapper.wait_ready(backend, 0.6),
                             "the port answers, but it is not this backend's listener")
        finally:
            server.close()
            await server.wait_closed()
            backend.stop()


class TokenRefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_dead_tokens_are_replaced_before_respawn(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free([f"f{i}" for i in range(1, 9)])
        inst = await r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        r.wrapper.store.set_account_state("t4", "dead")
        tokens, fresh, degraded = await r.wrapper.refresh_instance_tokens(inst)
        self.assertEqual(len(tokens), 5)
        self.assertNotIn("t2", tokens)
        self.assertNotIn("t4", tokens)
        self.assertEqual(sorted(t for t in tokens if t in ("t1", "t3", "t5")),
                         ["t1", "t3", "t5"])
        self.assertEqual(sorted(fresh), sorted(set(tokens) - {"t1", "t3", "t5"}))
        self.assertEqual(len(fresh), 2)
        self.assertFalse(degraded)
        accounts = {a.token: a for a in r.wrapper.store.accounts()}
        for token in fresh:
            self.assertEqual((accounts[token].state, accounts[token].assigned_to),
                             ("assigned", inst.uid))

    async def test_zero_quota_token_is_reusable_after_reset(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free(["x1"])
        inst = await r.instance()
        r.wrapper.store.set_account_quota("x1", 100, 0, "")
        r.wrapper.store.quarantine_dead()
        self.assertEqual(r.wrapper.allocate_tokens("other", 1), [])
        r.wrapper.store.set_account_quota("x1", 100, 40, "")
        self.assertEqual(r.wrapper.allocate_tokens("other", 1), ["x1"])

    async def test_release_returns_tokens_to_the_probe_loop(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free(["u1", "p1"])
        inst = await r.instance(tokens=("t1",))
        # unprobed and bandwidth-exhausted alike: neither is a revocation, and
        # quarantined tokens are never probed again
        r.wrapper.store.set_account_quota("u1", 50, 0, "")
        r.wrapper.store.set_account_state("u1", "assigned", inst.uid)
        r.wrapper.release_tokens(["u1", "p1"])
        accounts = {a.token: a for a in r.wrapper.store.accounts()}
        self.assertEqual(accounts["u1"].state, "free")
        self.assertEqual(accounts["p1"].state, "free")

    async def test_probe_revocation_swaps_before_respawn(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free(["f1"])
        inst = await r.instance()
        probed = []

        async def revoke(account):
            probed.append(account.token)
            if account.token == "t3":
                r.wrapper.store.set_account_state("t3", "dead")
        r.wrapper.probe_account = revoke
        tokens, fresh, degraded = await r.wrapper.refresh_instance_tokens(inst)
        self.assertEqual(sorted(probed), ["t1", "t2", "t3", "t4", "t5"])
        self.assertNotIn("t3", tokens)
        self.assertIn("f1", fresh)
        self.assertFalse(degraded)

    async def test_empty_free_pool_degrades_but_respawns(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = await r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        tokens, fresh, degraded = await r.wrapper.refresh_instance_tokens(inst)
        self.assertTrue(degraded)
        self.assertEqual(fresh, [])
        self.assertEqual(len(tokens), 4)       # survivors still serve
        inst.backend.stop()
        ok, recon_degraded = await r.wrapper._recover_once(inst)
        self.assertTrue(ok)
        self.assertTrue(recon_degraded)
        self.assertEqual(len(r.spawns("recover")), 1)
        self.assertEqual(len(inst.tokens), 4)

    async def test_failed_swap_returns_fresh_tokens_to_free(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        r.seed_free(["f1", "f2"])
        inst = await r.instance(tokens=("t1", "t2", "t3"))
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
        inst = await r.instance()
        r.wrapper.store.set_account_state("t2", "dead")

        async def work():
            port = free_port()
            return await r.wrapper.swap_backend(inst, [t for t in inst.tokens if t != "t2"],
                                                port, why="rotate")

        lock = r.wrapper.swap_lock(inst.uid)
        await lock.acquire()
        task = asyncio.create_task(work())
        for _ in range(50):
            if task.done() or r.spawns("rotate"):
                break
            await asyncio.sleep(0.01)
        self.assertEqual(r.spawns("rotate"), [], "swap must wait for the instance lock")
        self.assertFalse(task.done(), "swap must wait for the instance lock")
        lock.release()
        replaced = await asyncio.wait_for(task, 5)
        self.assertIsNotNone(replaced)
        self.assertTrue(inst.backend.alive())

    async def test_recover_once_completes_under_its_lock(self):
        r = RecoveryHarness(self, LISTENING_BACKEND)
        inst = await r.instance()
        r.wrapper.store.set_account_state("t2", "dead")
        inst.backend.stop()
        ok = await asyncio.wait_for(r.wrapper._recover_once(inst), 5)
        self.assertTrue(ok)
        self.assertEqual(len(inst.tokens), 4)   # no free accounts: survivors only
