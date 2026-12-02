"""Observability in the foxyvpn-pool wrapper: per-backend log capture,
exact exit bookkeeping and front failure classification.
"""

import asyncio
import importlib.util
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from argparse import Namespace

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WRAPPER = os.path.join(REPO, "pools", "foxyvpn-pool", "wrapper", "wrapper.py")
ISO_UTC = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
CONNECT = b"CONNECT example.com:443 HTTP/1.1\r\n\r\n"


def load_wrapper():
    spec = importlib.util.spec_from_file_location("foxyvpn_pool_wrapper", WRAPPER)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod   # @dataclass resolves the class module here
    spec.loader.exec_module(mod)
    return mod


def read_events(path):
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


class Harness:
    """A Wrapper wired to a fake foxyvpn executable and a temp pool dir,
    with the production timeouts shortened so failures arrive quickly."""

    def __init__(self, tmp, backend_source):
        self.tmp = tmp
        self.w = load_wrapper()
        self.w.EXIT_POLL_SECONDS = 0.1
        self.w.SOCKS_REPLY_TIMEOUT = 0.3
        self.w.CLIENT_REQUEST_TIMEOUT = 0.3
        self.w.BACKEND_DIAL_TIMEOUT = 0.5
        self.events_path = os.path.join(tmp, "events.jsonl")
        self.w.EVENTS = self.w.EventLog(self.events_path)
        backend_py = os.path.join(tmp, "fake_backend.py")
        with open(backend_py, "w", encoding="utf-8") as fh:
            fh.write(backend_source)
        fake = os.path.join(tmp, "foxyvpn")
        with open(fake, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\nexec "{sys.executable}" "{backend_py}" "$@"\n')
        os.chmod(fake, stat.S_IRWXU)
        self.wrapper = self.w.Wrapper(Namespace(
            db=os.path.join(tmp, "db.sqlite"), pool=os.path.join(tmp, "pool.txt"),
            auth_dir=tmp, pool_dir=os.path.join(tmp, "pool"), foxyvpn=fake,
            guardian="", bind_host="127.0.0.1", poll_interval=600, ui_token=""))


class BackendExitTest(unittest.TestCase):
    def test_exit_is_recorded_with_time_code_and_log(self):
        source = textwrap.dedent("""\
            import sys, time
            print("proxy pass renewal failed, retrying", file=sys.stderr, flush=True)
            time.sleep(0.4)
            print("renewal blocked, exiting for supervisor restart", file=sys.stderr, flush=True)
            sys.exit(3)
            """)
        with tempfile.TemporaryDirectory() as tmp:
            h = Harness(tmp, source)
            inst = h.w.Instance(uid="client-a", public_port=20000, internal_port=43000)
            inst.backend = h.wrapper.spawn_backend(inst, [], 43000, why="test")
            h.wrapper.instances[inst.uid] = inst
            # recording only: recovery would swap inst.backend mid-watch
            h.wrapper.schedule_recovery = lambda inst: None

            async def watch():
                task = asyncio.create_task(h.wrapper.watch_backends())
                await asyncio.sleep(1.2)
                task.cancel()

            asyncio.run(watch())

            backend = inst.backend
            ran = backend.exited_at - backend.started_at
            self.assertGreaterEqual(ran, 0.4)   # ran its full 0.4s ...
            self.assertLess(ran, 1.0)           # ... and its death was noticed within a tick
            self.assertFalse(backend.alive())   # supervise() still sees a dead process
            with open(h.wrapper.backend_log(inst.uid), encoding="utf-8") as fh:
                self.assertIn("--- wrapper spawn", fh.read())
                fh.seek(0)
                self.assertIn("renewal blocked, exiting for supervisor restart", fh.read())

            spawn, exits = [e for e in read_events(h.events_path) if e["ev"] == "spawn"], \
                           [e for e in read_events(h.events_path) if e["ev"] == "exit"]
            self.assertEqual(len(exits), 1)     # one line per death, not per tick
            self.assertRegex(exits[0]["ts"], ISO_UTC)
            self.assertEqual((spawn[0]["why"], spawn[0]["pid"]),
                             ("test", backend.proc.pid))
            self.assertEqual((exits[0]["uid"], exits[0]["why"], exits[0]["code"], exits[0]["ran_s"]),
                             ("client-a", "test", 3, round(ran)))
            h.wrapper.store.db.close()


class FrontFailureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.h = Harness(self._tmp.name, "")
        self.addCleanup(self.h.wrapper.store.db.close)

    async def _serve(self, handler):
        server = await asyncio.start_server(handler, "127.0.0.1", 0)

        async def close():
            server.close()
            await server.wait_closed()

        self.addAsyncCleanup(close)
        return ("127.0.0.1", server.sockets[0].getsockname()[1])

    async def _front_port(self, backend):
        front = self.h.w.Front("127.0.0.1", 0, uid="client-a")
        await front.start()
        self.addAsyncCleanup(front.close)
        if backend is not None:
            front.point_at(backend)
        return front._server.sockets[0].getsockname()[1]

    async def _connect(self, port, payload=b""):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.addAsyncCleanup(writer.close)
        if payload:
            writer.write(payload)
            await writer.drain()
        return reader, writer

    async def _front_events(self, count=1):
        """Wait for the front to publish `count` failure summaries."""
        for _ in range(100):
            evs = [e for e in read_events(self.h.events_path) if e["ev"] == "front"]
            if len(evs) >= count:
                return evs
            await asyncio.sleep(0.05)
        self.fail(f"expected {count} front failure summary event(s)")

    @staticmethod
    async def _drain(reader, writer):
        """Read everything, answer nothing: a backend that hangs."""
        while await reader.read(65536):
            pass
        writer.close()

    @staticmethod
    async def _socks_then_silence(reader, writer):
        """Answer the SOCKS5 handshake, then never answer the tunnel."""
        await reader.readexactly(2)
        writer.write(b"\x05\x00")
        await writer.drain()
        await reader.readexactly(4)
        await reader.readexactly((await reader.readexactly(1))[0] + 2)
        writer.write(b"\x05\x00\x00\x01" + b"\x00" * 6)
        await writer.drain()
        while await reader.read(65536):
            pass
        writer.close()

    async def test_dead_backend_is_a_dial_failure(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead = ("127.0.0.1", probe.getsockname()[1])
        reader, writer = await self._connect(await self._front_port(dead), CONNECT)
        self.assertEqual(await reader.read(), b"")   # front gives up without a reply
        writer.close()
        ev = (await self._front_events())[0]
        self.assertEqual((ev["uid"], ev["fail"], ev["accepted"], ev["bridged"]),
                         ("client-a", {"backend_dial_failed": 1}, 1, 0))

    async def test_backend_that_never_answers_is_a_reply_timeout(self):
        backend = await self._serve(self._drain)
        reader, writer = await self._connect(await self._front_port(backend), CONNECT)
        self.assertTrue((await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 502"))
        writer.close()
        ev = (await self._front_events())[0]
        self.assertEqual(ev["fail"], {"greet_timeout": 1})

    async def test_request_without_an_answer_is_reported(self):
        backend = await self._serve(self._socks_then_silence)
        reader, writer = await self._connect(await self._front_port(backend), CONNECT)
        self.assertTrue((await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200"))
        writer.write(b"GET / HTTP/1.1\r\n\r\n")
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()
        ev = (await self._front_events())[0]
        self.assertEqual((ev["fail"], ev["accepted"], ev["bridged"]),
                         ({"no_upstream_data": 1}, 1, 1))
        self.assertEqual(ev["backend"], "%s:%d" % backend)

    async def test_client_that_never_speaks_is_reported(self):
        backend = await self._serve(self._drain)
        reader, writer = await self._connect(await self._front_port(backend))
        ev = (await self._front_events())[0]
        self.assertEqual(ev["fail"], {"client_silent": 1})
        self.assertEqual(await reader.read(), b"")
        writer.close()

    async def test_failures_are_summarised_once_per_minute(self):
        self.h.w.FRONT_SUMMARY_SECONDS = 0.6
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead = ("127.0.0.1", probe.getsockname()[1])
        front = self.h.w.Front("127.0.0.1", 0, uid="client-a")
        await front.start()
        self.addAsyncCleanup(front.close)
        front.point_at(dead)
        port = front._server.sockets[0].getsockname()[1]
        for _ in range(3):                      # three clients fail inside one window
            await self._connect(port, CONNECT)
        await asyncio.sleep(1.4)                # every dial gave up and the window passed
        self.assertEqual([e["fail"] for e in await self._front_events()],
                         [{"backend_dial_failed": 1}])   # the first goes out at once
        front.flush_stats()                     # the wrapper ticks this once a second
        self.assertEqual([e["fail"] for e in await self._front_events(2)],
                         [{"backend_dial_failed": 1}, {"backend_dial_failed": 2}])


LISTENING_BACKEND = textwrap.dedent("""\
    import socket, sys, time
    i = sys.argv.index("--listen")
    host, port = sys.argv[i + 1].rsplit(":", 1)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind((host, int(port)))
    s.listen(8)
    print("fake backend listening", file=sys.stderr, flush=True)
    time.sleep(30)
""")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class StartRaceTest(unittest.TestCase):
    """store rows exist before their fronts do during the startup probe:
    /register and /country on such a uid must restore it in place."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.h = Harness(self._tmp.name, LISTENING_BACKEND)
        self.addCleanup(self.h.wrapper.store.db.close)

    def _seed(self):
        inst = self.h.w.Instance(uid="client-a", public_port=free_port(),
                                 internal_port=free_port(), country="US")
        self.h.wrapper.store.put_instance(inst)
        return inst

    async def _handle(self, path, **query):
        return await self.h.wrapper.handle(path, {k: [v] for k, v in query.items()})

    async def _cleanup(self):
        for inst in list(self.h.wrapper.instances.values()):
            if inst.front is not None:
                await inst.front.close()
            if inst.backend is not None:
                inst.backend.stop()

    def test_country_on_store_only_instance_restores_in_place(self):
        inst = self._seed()

        async def go():
            try:
                return (await self._handle("/country", uid=inst.uid, country="JP"),
                        self.h.wrapper.instances.get(inst.uid))
            finally:
                await self._cleanup()

        (code, _ctype, body), tracked = asyncio.run(go())
        self.assertEqual(code, 200)
        self.assertEqual((json.loads(body)["uid"], json.loads(body)["port"]),
                         (inst.uid, inst.public_port))
        self.assertIsNotNone(tracked)
        self.assertEqual((tracked.country, tracked.backend.why), ("JP", "restore"))
        self.assertEqual(tracked.front.backend, ("127.0.0.1", inst.internal_port))
        spawns = [e for e in read_events(self.h.events_path) if e["ev"] == "spawn"]
        self.assertEqual([(e["uid"], e["why"]) for e in spawns], [(inst.uid, "restore")])

    def test_register_on_store_only_instance_keeps_its_port(self):
        inst = self._seed()

        async def go():
            try:
                return (await self._handle("/register", uid=inst.uid),
                        self.h.wrapper.instances.get(inst.uid))
            finally:
                await self._cleanup()

        (code, _ctype, body), tracked = asyncio.run(go())
        payload = json.loads(body)
        self.assertEqual((code, payload["uid"], payload["port"]),
                         (200, inst.uid, inst.public_port))
        self.assertEqual(tracked.front.backend, ("127.0.0.1", inst.internal_port))

    def test_country_for_unknown_uid_is_404(self):
        async def go():
            return await self._handle("/country", uid="nobody", country="JP")

        code, _ctype, _body = asyncio.run(go())
        self.assertEqual(code, 404)


class RestartWindowTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.h = Harness(self._tmp.name, LISTENING_BACKEND)
        self.addCleanup(self.h.wrapper.store.db.close)

    def test_kill_our_backends_waits_for_the_port(self):
        port = free_port()
        marker = os.path.join(self._tmp.name, "graceful")
        code = ("import os, signal, socket, sys, time\n"
                "if os.fork():\n"
                "    raise SystemExit(0)\n"
                "def bye(*_):\n"
                "    time.sleep(0.3)\n"
                f"    open({marker!r}, 'w').write('term')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, bye)\n"
                "s = socket.socket()\n"
                "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                f"s.bind(('127.0.0.1', {port}))\n"
                "s.listen(1)\n"
                "while True: time.sleep(0.05)\n")
        # an orphan: its /proc entry vanishes the moment it exits
        subprocess.Popen(
            [sys.executable, "-c", code, "foxyvpn",
             str(self.h.wrapper.args.pool_dir)]).wait()
        self.addCleanup(self.h.wrapper.kill_our_backends)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:     # wait until the port is held
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        started = time.monotonic()
        self.h.wrapper.kill_our_backends()
        self.assertLess(time.monotonic() - started, 2.0)   # the wait ended on its own
        self.assertTrue(os.path.exists(marker))            # SIGTERM, not SIGKILL
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", port))


class ApiBindTest(unittest.TestCase):
    def test_api_bind_defaults_to_the_data_plane_bind(self):
        mod = load_wrapper()
        self.assertEqual(
            mod.api_bind_host(Namespace(bind_host="10.1.2.3", api_bind_host=None)),
            "10.1.2.3")
        self.assertEqual(
            mod.api_bind_host(Namespace(bind_host="10.1.2.3",
                                        api_bind_host="127.0.0.1")),
            "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
