#!/usr/bin/env python3
"""ipv.rent trial-proxy pool: one credential set per client, behind a stable port.

`ipv-register` on Oracle harvests free-trial residential proxies from
app.ipv.rent and appends `host:port:user:pass` lines to its `proxies.txt`.
Each line is one credential set with four endpoints (rotating/sticky ×
http/socks5) that all share a single 0.1 GB grant.  This wrapper turns that
flat file into a multi-client service for a trusted network:

* every client (`uid` of its choosing) gets a **stable public port**;
* the port speaks **HTTP proxy and SOCKS5** (the front sniffs the first
  byte), so `curl -x http://…` and `--socks5-hostname` both work;
* the upstream endpoint is fixed per instance (`mode` + `protocol` from
  `connection_options`): rotating for per-request exits, sticky for one
  exit for the life of the upstream session;
* the grant is polled from `GET /api/packages/<id>` (Bearer JWT).  An
  instance whose grant is under `--rotate-below-mb` (default: all of it) is
  moved to a fresh credential set **before** it runs dry, behind the relay,
  so the client's port never changes;
* `GET /sub[?uid=…]` emits mihomo subscription YAML for those ports.

Data
----
`--accounts` is `accounts.jsonl` from ipv-register (read every cycle, so a
running register is picked up without a restart).  Only records with
`credentials` and a `package_id` are usable.  `--proxies` (its `proxies.txt`)
is an optional seed for records whose package is already gone; those have no
quota probe and are only handed out when `--allow-unprobed` is set.

The files hold credentials: 0600, and never served by the API.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
import signal
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ACCOUNTS = os.path.join(HERE, "accounts.jsonl")
DEFAULT_PROXIES = os.path.join(HERE, "proxies.txt")
DEFAULT_DB = os.path.join(HERE, "db.sqlite")
DEFAULT_LOG_DIR = os.path.join(HERE, "logs")
API = "https://app.ipv.rent"
PORT_BASE = 22000
BACKEND_READY_TIMEOUT = 25.0
RESERVED_PATHS = {"register", "delete", "sub", "status", "ui-state", "list-servers"}


def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S]"), msg, flush=True)


def safe_name(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", uid)[:64] or "anon"


@dataclass
class Account:
    username: str
    password: str
    host: str = "residential.ipv.rent"
    package_id: int | None = None
    token: str = ""
    email: str = ""
    mode: str = "rotating"
    protocol: str = "http"
    quota_max_mb: float = 0.0
    quota_left_mb: float = 0.0
    probed_at: float = 0.0
    state: str = "free"       # free | assigned | dead
    assigned_to: str = ""
    error: str = ""

    @property
    def key(self) -> str:
        # One credential set has four endpoints; the endpoint is part of the
        # identity because each is a separate upstream exit.
        return f"{self.username}:{self.password}:{self.mode}:{self.protocol}"

    @property
    def port(self) -> int:
        # port_override lets a test point the front at a local upstream.
        override = getattr(self, "_port_override", None)
        if override:
            return int(override)
        base = 9000 if self.mode == "rotating" else 10000
        return base + (0 if self.protocol == "http" else 2000)

    def upstream(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class Instance:
    uid: str
    public_port: int
    account: Account | None = None
    mode: str = "rotating"
    protocol: str = "http"
    added: float = field(default_factory=time.time)
    swaps: int = 0
    error: str = ""


class Store:
    """State DB: client ports are monotonic and survive restarts."""

    def __init__(self, path: str, host: str = "127.0.0.1"):
        self.path = path
        self.host = host
        self._lock = threading.Lock()
        import sqlite3
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS instances (
            uid TEXT PRIMARY KEY, public_port INTEGER NOT NULL,
            mode TEXT NOT NULL, protocol TEXT NOT NULL,
            added REAL NOT NULL, swaps INTEGER NOT NULL DEFAULT 0);
        """)
        self.db.commit()

    def next_port(self, base: int = PORT_BASE) -> int:
        with self._lock:
            row = self.db.execute("SELECT v FROM meta WHERE k='next_port'").fetchone()
            port = int(row["v"]) if row is not None else base
            self.db.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('next_port',?)",
                            (str(port + 1),))
            self.db.commit()
            return port

    def set_port(self, uid: str, port: int) -> None:
        with self._lock:
            self.db.execute("UPDATE instances SET public_port=? WHERE uid=?",
                            (port, uid))
            self.db.commit()

    def ephemeral_port(self) -> int:
        """A free TCP port on the bind host, for tests and --port-base 0."""
        s = socket.socket()
        try:
            s.bind((self.host, 0))
            return s.getsockname()[1]
        finally:
            s.close()

    def instances(self) -> list[Instance]:
        rows = self.db.execute(
            "SELECT uid, public_port, mode, protocol, added, swaps FROM instances"
        ).fetchall()
        return [Instance(uid=r["uid"], public_port=r["public_port"], mode=r["mode"],
                         protocol=r["protocol"], added=r["added"], swaps=r["swaps"])
                for r in rows]

    def instance(self, uid: str) -> Instance | None:
        row = self.db.execute(
            "SELECT uid, public_port, mode, protocol, added, swaps FROM instances WHERE uid=?",
            (uid,)).fetchone()
        if not row:
            return None
        return Instance(uid=row["uid"], public_port=row["public_port"],
                        mode=row["mode"], protocol=row["protocol"],
                        added=row["added"], swaps=row["swaps"])

    def put_instance(self, inst: Instance) -> None:
        with self._lock:
            self.db.execute(
                "INSERT INTO instances(uid,public_port,mode,protocol,added,swaps) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET "
                "public_port=excluded.public_port, mode=excluded.mode, "
                "protocol=excluded.protocol, swaps=excluded.swaps",
                (inst.uid, inst.public_port, inst.mode, inst.protocol,
                 inst.added, inst.swaps))
            self.db.commit()

    def delete_instance(self, uid: str) -> None:
        with self._lock:
            self.db.execute("DELETE FROM instances WHERE uid=?", (uid,))
            self.db.commit()


class Front:
    """Stable public port; each connection is bound to the account it arrived on.

    A swap only affects connections that arrive after it: an in-flight
    CONNECT/SOCKS tunnel keeps talking to the old credential set until it
    closes, so nobody sees a reset.
    """

    # Bytes moved for the account this front currently serves; the wrapper
    # rotates before the upstream grant runs dry.
    on_bytes = None

    def __init__(self, host: str, port: int):
        self.host = host
        self.port = port
        self.account: Account | None = None
        self._server: asyncio.AbstractServer | None = None
        self._relays: dict[int, dict] = {}
        self._next_id = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        if not self.port:
            # port 0: the OS picked one; remember it for status/subscription.
            self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        for rec in list(self._relays.values()):
            for w in (rec.get("writer"), rec.get("bw")):
                with contextlib.suppress(Exception):
                    w.close()
        self._relays.clear()

    def relay_count(self) -> int:
        return len(self._relays)

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        account = self.account
        if account is None:
            writer.write(b"HTTP/1.1 503 No upstream\r\nContent-Length: 0\r\n"
                         b"Connection: close\r\n\r\n")
            with contextlib.suppress(Exception):
                await writer.drain()
            writer.close()
            return
        self._next_id += 1
        ident = self._next_id
        self._relays[ident] = {"writer": writer, "added": time.monotonic()}
        try:
            await self._pipe(reader, writer, account)
        finally:
            self._relays.pop(ident, None)
            with contextlib.suppress(Exception):
                writer.close()

    async def _pipe(self, reader: asyncio.StreamReader,
                    writer: asyncio.StreamWriter, account: Account) -> None:
        try:
            first = await asyncio.wait_for(reader.readexactly(1), timeout=60)
        except Exception:
            return
        if first == b"\x05":
            ok = await self._socks5(reader, writer, account)
        elif first in (b"C", b"c"):
            ok = await self._connect(first, reader, writer, account)
        else:
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\n"
                         b"Connection: close\r\n\r\n")
            with contextlib.suppress(Exception):
                await writer.drain()
            return
        if not ok:
            return
        await self._relay(reader, writer, account)

    async def _dial(self, account: Account) -> tuple[Any, Any]:
        """(reader, writer) to the upstream endpoint, or (None, None)."""
        try:
            return await asyncio.wait_for(
                asyncio.open_connection(account.host, account.port),
                timeout=BACKEND_READY_TIMEOUT)
        except Exception:
            return None, None

    async def _socks5(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter, account: Account) -> bool:
        try:
            nm = (await asyncio.wait_for(reader.readexactly(1), timeout=60))[0]
            methods = await asyncio.wait_for(reader.readexactly(nm), timeout=60)
            # Only no-auth (0x00) and user/pass (0x02); the front injects
            # the credentials upstream, so the client needs none.
            writer.write(b"\x05\x00" if 0 in methods else b"\x05\x02")
            await writer.drain()
            if 0 not in methods:
                ver = (await asyncio.wait_for(reader.readexactly(1), timeout=60))[0]
                if ver != 1:
                    return False
                ul = (await asyncio.wait_for(reader.readexactly(1), timeout=60))[0]
                await asyncio.wait_for(reader.readexactly(ul), timeout=60)
                pl = (await asyncio.wait_for(reader.readexactly(1), timeout=60))[0]
                await asyncio.wait_for(reader.readexactly(pl), timeout=60)
                writer.write(b"\x01\x00")
                await writer.drain()
            req = await asyncio.wait_for(reader.readexactly(4), timeout=60)
            if req[1] != 1:
                return False
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(await reader.readexactly(4))
            elif atyp == 3:
                n = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(n)).decode("utf-8", "replace")
            else:
                host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
            port = struct.unpack("!H", await reader.readexactly(2))[0]
        except Exception:
            return False
        if account.protocol != "socks5":
            # An http-only instance has no socks5 listener; tell the client
            # the address type is unsupported instead of timing out.
            writer.write(b"\x05\x08\x00\x01" + b"\x00" * 6)
            with contextlib.suppress(Exception):
                await writer.drain()
            return False
        br, bw = await self._dial(account)
        if bw is None:
            writer.write(b"\x05\x05\x00\x01" + b"\x00" * 6)
            with contextlib.suppress(Exception):
                await writer.drain()
            return False
        try:
            if not await self._socks5_auth(br, bw, account):
                raise ValueError("upstream auth failed")
            hb = host.encode()
            bw.write(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack("!H", port))
            await bw.drain()
            r = await asyncio.wait_for(br.readexactly(10), timeout=25)
            if r[1] != 0:
                raise ValueError(f"upstream refused rep={r[1]}")
        except Exception as exc:
            log(f"socks5 upstream {account.username}:{account.port} failed: "
                f"{type(exc).__name__}: {exc}")
            for w in (writer, bw):
                with contextlib.suppress(Exception):
                    w.close()
            return False
        writer.write(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + struct.pack("!H", 0))
        with contextlib.suppress(Exception):
            await writer.drain()
        self._swap_writer(writer, br, bw)
        return True

    @staticmethod
    async def _socks5_auth(br: asyncio.StreamReader,
                           bw: asyncio.StreamWriter, account: Account) -> bool:
        """RFC 1928/1929 greeting; falls back to no-auth when offered."""
        um, pm = account.username.encode(), account.password.encode()
        bw.write(b"\x05\x02\x00\x02")
        await bw.drain()
        greet = await asyncio.wait_for(br.readexactly(2), timeout=25)
        if greet[1] == 0:
            return True
        if greet[1] != 0x02:
            return False
        bw.write(b"\x01" + bytes([len(um)]) + um + bytes([len(pm)]) + pm)
        await bw.drain()
        return (await asyncio.wait_for(br.readexactly(2), timeout=25))[1] == 0

    async def _connect(self, first: bytes, reader: asyncio.StreamReader,
                       writer: asyncio.StreamWriter, account: Account) -> bool:
        try:
            buf = first
            deadline = time.monotonic() + 60
            while b"\r\n\r\n" not in buf:
                if len(buf) > 32768 or time.monotonic() > deadline:
                    raise ValueError("bad handshake")
                more = await asyncio.wait_for(reader.read(4096), timeout=60)
                if not more:
                    raise ValueError("truncated")
                buf += more
            parts = buf.split(b"\r\n", 1)[0].decode("latin1").split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                raise ValueError("not CONNECT")
            host, _, port_s = parts[1].rpartition(":")
            port = int(port_s)
        except Exception:
            return False
        if account.protocol != "http":
            # socks5-only instance: the http CONNECT ports (11000/12000)
            # speak socks5, so the proxy CONNECT would never be answered.
            writer.write(b"HTTP/1.1 501 Not Implemented\r\nContent-Length: 0\r\n\r\n")
            with contextlib.suppress(Exception):
                await writer.drain()
            return False
        br, bw = await self._dial(account)
        if bw is None:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            with contextlib.suppress(Exception):
                await writer.drain()
            return False
        try:
            req = (f"CONNECT {host}:{port} HTTP/1.1\r\n"
                   f"Host: {host}:{port}\r\n"
                   f"Proxy-Authorization: Basic {self._basic(account)}\r\n\r\n")
            bw.write(req.encode())
            await bw.drain()
            head = await asyncio.wait_for(br.readuntil(b"\r\n\r\n"), timeout=25)
            if b" 200" not in head.split(b"\r\n", 1)[0]:
                raise ValueError("upstream refused")
        except Exception:
            for w in (writer, bw):
                with contextlib.suppress(Exception):
                    w.close()
            return False
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        with contextlib.suppress(Exception):
            await writer.drain()
        left = buf.split(b"\r\n\r\n", 1)[1]
        if left:
            bw.write(left)
            with contextlib.suppress(Exception):
                await bw.drain()
        self._swap_writer(writer, br, bw)
        return True

    @staticmethod
    def _basic(account: Account) -> str:
        import base64
        raw = f"{account.username}:{account.password}".encode()
        return base64.b64encode(raw).decode()

    def _swap_writer(self, writer: asyncio.StreamWriter,
                     br: asyncio.StreamReader, bw: asyncio.StreamWriter) -> None:
        for rec in self._relays.values():
            if rec.get("writer") is writer:
                rec["br"], rec["bw"] = br, bw
                return

    async def _relay(self, reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter, account: Account) -> None:
        rec = next((r for r in self._relays.values() if r.get("writer") is writer), None)
        if rec is None or rec.get("bw") is None:
            return
        bw, br = rec["bw"], rec["br"]
        on_bytes = self.on_bytes

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while True:
                    data = await src.read(65536)
                    if not data:
                        break
                    dst.write(data)
                    await dst.drain()
                    if on_bytes is not None:
                        on_bytes(len(data))
            except Exception:
                pass
            finally:
                with contextlib.suppress(Exception):
                    dst.close()

        await asyncio.gather(pipe(reader, bw), pipe(br, writer),
                             return_exceptions=True)


class Wrapper:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.store = Store(args.db, args.bind_host)
        self.accounts: dict[str, Account] = {}
        self.instances: dict[str, Instance] = {}
        self.fronts: dict[str, Front] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self.usage: dict[str, float] = {}         # account key -> MB this boot
        self.usage_file = os.path.join(args.log_dir, "usage.json")

    # -- account supply ---------------------------------------------------
    def read_accounts(self) -> int:
        """Parse accounts.jsonl (+ optional proxies.txt seed) into the pool."""
        found: dict[str, Account] = {}

        def add(rec: dict) -> None:
            creds = rec.get("credentials") or {}
            username, password = creds.get("username"), creds.get("password")
            if not username or not password:
                return
            opts = [o for o in (rec.get("connection_options") or [])
                    if o.get("mode") in ("rotating", "sticky")
                    and o.get("protocol") in ("http", "socks5")]
            if not opts:
                return
            traffic = rec.get("traffic") or {}
            quota_max = quota_left = 0.0
            with contextlib.suppress(ValueError, TypeError):
                quota_max = float(traffic.get("purchased_gb") or 0) * 1024
                quota_left = float(traffic.get("left_gb") or 0) * 1024
            for opt in opts:
                # One credential set, four endpoints; each endpoint is its
                # own pool entry because they are four separate identities.
                acct = Account(username=username, password=password,
                               package_id=rec.get("package_id"),
                               token=rec.get("token") or "",
                               email=rec.get("email") or "",
                               mode=opt["mode"], protocol=opt["protocol"],
                               quota_max_mb=quota_max, quota_left_mb=quota_left)
                found[acct.key] = acct

        try:
            with open(self.args.accounts, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict):
                        add(rec)
        except OSError as exc:
            log(f"accounts {exc}")

        if self.args.proxies and os.path.exists(self.args.proxies):
            try:
                with open(self.args.proxies, encoding="utf-8") as fh:
                    for line in fh:
                        parts = line.strip().split(":")
                        if len(parts) != 4:
                            continue
                        host, _port, username, password = parts
                        if any(a.username == username and a.password == password
                               for a in found.values()):
                            continue
                        # A seed line carries one endpoint, but the credential
                        # set always has all four; add them.
                        for m in ("rotating", "sticky"):
                            for p in ("http", "socks5"):
                                acct = Account(username=username, password=password,
                                               host=host, mode=m, protocol=p)
                                found[acct.key] = acct
            except OSError as exc:
                log(f"proxies {exc}")

        # A reloaded record keeps the live probe numbers, not the stale file.
        live = {i.account.key for i in self.instances.values()
                if i.account is not None}
        for key, acct in found.items():
            old = self.accounts.get(key)
            if old is not None:
                acct.quota_left_mb = old.quota_left_mb
                acct.quota_max_mb = old.quota_max_mb
                acct.probed_at = old.probed_at
                acct.error = old.error
            # "assigned" only while a live instance holds it; a restart or a
            # delete that raced the reload must not strand an account.
            held = key in live and (old is None or old.assigned_to in live)
            acct.state = ("assigned" if held
                          else "dead" if old is not None and old.state == "dead"
                          else "free")
            acct.assigned_to = old.assigned_to if (old and held) else ""
        self.accounts = found
        return len(found)

    def _probe(self, acct: Account) -> None:
        """One GET /api/packages/<id>; 401/403 means the grant is gone."""
        if not acct.package_id or not acct.token:
            acct.error = "no package"
            return
        req = urllib.request.Request(
            f"{API}/api/packages/{acct.package_id}",
            headers={"Authorization": "Bearer " + acct.token,
                     "User-Agent": "ipv-pool/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as exc:
            acct.state = "dead" if exc.code in (401, 403) else acct.state
            acct.error = f"packages {exc.code}"
            acct.probed_at = time.time()
            return
        except Exception as exc:  # noqa: BLE001 - a slow API is not a dead grant
            acct.error = f"{type(exc).__name__}"
            return
        traffic = payload.get("traffic") or {}
        with contextlib.suppress(ValueError, TypeError):
            acct.quota_max_mb = float(traffic.get("purchased_gb") or 0) * 1024
            acct.quota_left_mb = float(traffic.get("left_gb") or 0) * 1024
        acct.probed_at = time.time()
        acct.error = ""
        if acct.state == "dead":
            acct.state = "free"

    async def probe_quota(self) -> None:
        todo = [a for a in self.accounts.values()
                if a.package_id and a.token and time.time() - a.probed_at > 120]
        if not todo:
            return
        log(f"quota probe: {len(todo)} accounts")
        loop = asyncio.get_running_loop()
        await asyncio.gather(*[loop.run_in_executor(None, self._probe, a)
                               for a in todo], return_exceptions=True)

    # -- assignment -------------------------------------------------------
    def _usable(self, acct: Account) -> bool:
        if acct.state == "dead":
            return False
        if acct.assigned_to:
            return False
        if not acct.probed_at and not self.args.allow_unprobed:
            return False
        return acct.quota_left_mb > 0 or acct.quota_max_mb == 0

    def allocate_account(self, uid: str, mode: str, protocol: str) -> Account | None:
        cands = [a for a in self.accounts.values() if self._usable(a)]
        # Prefer the fullest grant; ties break by username for determinism.
        cands.sort(key=lambda a: (-a.quota_left_mb, a.username))
        for acct in cands:
            if acct.mode == mode and acct.protocol == protocol:
                acct.state = "assigned"
                acct.assigned_to = uid
                return acct
        return None

    def release_account(self, inst: Instance) -> None:
        acct = inst.account
        if acct is None or acct.assigned_to != inst.uid:
            return
        acct.assigned_to = ""
        acct.state = "free"

    # -- lifecycle --------------------------------------------------------
    def _spawn_front(self, inst: Instance) -> Front:
        front = Front(self.args.bind_host, inst.public_port)
        front.account = inst.account
        front.on_bytes = self._on_bytes(inst.uid)
        self.fronts[inst.uid] = front
        return front

    def _on_bytes(self, uid: str):
        def add(n: int) -> None:
            inst = self.instances.get(uid)
            if inst is None or inst.account is None:
                return
            key = inst.account.key
            self.usage[key] = self.usage.get(key, 0.0) + n / 1048576.0
        return add

    async def create_instance(self, uid: str, mode: str = "rotating",
                              protocol: str = "http") -> Instance:
        inst = self.store.instance(uid)
        if inst is None:
            port = (self.store.next_port(self.args.port_base)
                    if self.args.port_base else self.store.ephemeral_port())
            inst = Instance(uid=uid, public_port=port,
                            mode=mode, protocol=protocol)
        else:
            # Re-register: release the account this uid already holds, else
            # the allocator counts it as taken and the pool leaks one.
            live = self.instances.get(uid)
            if live is not None:
                self.release_account(live)
                front = self.fronts.pop(uid, None)
                if front is not None:
                    await front.close()
            inst.mode, inst.protocol = mode, protocol
        acct = self.allocate_account(uid, mode, protocol)
        if acct is None:
            inst.error = "no free account with quota"
            self.store.put_instance(inst)
            raise RuntimeError(inst.error)
        inst.account = acct
        inst.error = ""
        self.instances[uid] = inst
        self.store.put_instance(inst)
        front = self._spawn_front(inst)
        await front.start()
        inst.public_port = front.port      # 0 base: the OS picked the port
        self.store.put_instance(inst)
        self.store.set_port(uid, inst.public_port)
        log(f"register {uid} → :{inst.public_port} ({acct.username}, {mode}/{protocol})")
        return inst

    async def delete_instance(self, uid: str) -> bool:
        inst = self.instances.pop(uid, None)
        front = self.fronts.pop(uid, None)
        if front is not None:
            await front.close()
        if inst is None:
            self.store.delete_instance(uid)
            return False
        if inst.account is not None:
            inst.account.assigned_to = ""
            inst.account.state = "free"
        self.store.delete_instance(uid)
        log(f"delete {uid}")
        return True

    async def rotate_instance(self, uid: str, mode: str | None = None,
                              protocol: str | None = None) -> Instance:
        inst = self.instances.get(uid)
        if inst is None:
            raise KeyError(uid)
        if mode:
            inst.mode = mode
        if protocol:
            inst.protocol = protocol
        old = inst.account
        acct = self.allocate_account(uid, inst.mode, inst.protocol)
        if acct is None:
            inst.error = "no free account with quota"
            raise RuntimeError(inst.error)
        if old is not None and old.key != acct.key:
            self.release_account(inst)
        inst.account = acct
        inst.error = ""
        inst.swaps += 1
        self.store.put_instance(inst)
        front = self.fronts.get(uid)
        if front is not None:
            front.account = acct      # new connections only; old ones drain
        log(f"rotate {uid} → {acct.username} ({inst.mode}/{inst.protocol})")
        return inst

    async def check_rotations(self) -> None:
        """Move instances whose grant is dry (or nearly) onto a fresh one."""
        for uid, inst in list(self.instances.items()):
            acct = inst.account
            if acct is None:
                continue
            if (acct.state == "dead"
                    or acct.quota_left_mb <= self.args.rotate_below_mb
                    or (self.args.rotate_after_mb > 0
                        and self.usage.get(acct.key, 0.0) >= self.args.rotate_after_mb)):
                try:
                    await self.rotate_instance(uid)
                except (RuntimeError, KeyError) as exc:
                    log(f"rotate {uid} skipped: {exc}")

    async def supervise(self) -> None:
        while True:
            try:
                await self.check_rotations()
            except Exception as exc:  # noqa: BLE001
                log(f"supervise error: {exc}")
            await asyncio.sleep(self.args.poll_interval)

    # -- API --------------------------------------------------------------
    def _instance_json(self, inst: Instance) -> dict:
        acct = inst.account
        return {
            "uid": inst.uid,
            "port": inst.public_port,
            "mode": inst.mode,
            "protocol": inst.protocol,
            "proxy": f"{inst.protocol}://{self.args.bind_host}:{inst.public_port}",
            "account": acct.username if acct else None,
            "quota_left_mb": round(acct.quota_left_mb, 3) if acct else 0,
            "quota_max_mb": round(acct.quota_max_mb, 3) if acct else 0,
            "probed_at": acct.probed_at if acct else 0,
            "swaps": inst.swaps,
            "added": inst.added,
            "error": inst.error,
        }

    def subscription(self, uid: str | None) -> str:
        insts = ([self.instances[uid]] if uid and uid in self.instances
                 else list(self.instances.values()) if not uid else [])
        lines = ["proxies:"]
        for inst in insts:
            name = f"ipv-{inst.uid}"
            lines += [f'  - name: "{name}"',
                      "    type: http" if inst.protocol == "http" else "    type: socks5",
                      f"    server: {self.args.advertise_host or self.args.bind_host}",
                      f"    port: {inst.public_port}",
                      "    udp: false"]
        lines += ["proxy-groups:", "  - name: ipv", "    type: select", "    proxies:"]
        for inst in insts:
            lines.append(f'      - "ipv-{inst.uid}"')
        lines += ["rules:", "  - MATCH,ipv"]
        return "\n".join(lines) + "\n"

    def status(self) -> dict:
        accounts = list(self.accounts.values())
        return {
            "host": self.args.bind_host,
            "instances": [self._instance_json(i) for i in self.instances.values()],
            "accounts": {
                "total": len(accounts),
                "free": sum(1 for a in accounts if a.state == "free"),
                "assigned": sum(1 for a in accounts if a.state == "assigned"),
                "dead": sum(1 for a in accounts if a.state == "dead"),
                "unprobed": sum(1 for a in accounts if not a.probed_at),
                "quota_left_mb": round(sum(a.quota_left_mb for a in accounts), 3),
            },
            "used_mb": {k: round(v, 3) for k, v in self.usage.items()},
        }

    def mihomo_export(self) -> str:
        """One node per instance; the front injects credentials upstream."""
        return self.subscription(None)

    async def handle(self, path: str, query: dict[str, list[str]]) -> tuple[int, str, str]:
        def one(name: str, default: str = "") -> str:
            return (query.get(name) or [default])[0]

        if path in ("/", "/ui-state"):
            return 200, "application/json", json.dumps(self.status(), indent=2)
        if path == "/register":
            uid = one("uid")
            if not uid:
                return 400, "text/plain", "uid required\n"
            mode = one("mode", "rotating")
            protocol = one("protocol", "http")
            if mode not in ("rotating", "sticky") or protocol not in ("http", "socks5"):
                return 400, "text/plain", "mode/protocol invalid\n"
            try:
                inst = await self.create_instance(uid, mode, protocol)
            except RuntimeError as exc:
                return 503, "text/plain", f"{exc}\n"
            return 200, "application/json", json.dumps(self._instance_json(inst))
        if path == "/delete":
            uid = one("uid")
            if not uid:
                return 400, "text/plain", "uid required\n"
            await self.delete_instance(uid)
            return 200, "application/json", json.dumps({"deleted": uid})
        if path == "/rotate":
            uid = one("uid")
            if not uid:
                return 400, "text/plain", "uid required\n"
            try:
                inst = await self.rotate_instance(uid, one("mode") or None,
                                                  one("protocol") or None)
            except KeyError:
                return 404, "text/plain", "unknown uid\n"
            except RuntimeError as exc:
                return 503, "text/plain", f"{exc}\n"
            return 200, "application/json", json.dumps(self._instance_json(inst))
        if path == "/sub":
            return 200, "text/yaml; charset=utf-8", self.subscription(one("uid") or None)
        if path == "/list-servers":
            rows = [{"host": a.host, "port": a.port, "mode": a.mode,
                     "protocol": a.protocol, "username": a.username}
                    for a in self.accounts.values()]
            return 200, "application/json", json.dumps({"servers": rows})
        if path == "/mihomo":
            return 200, "text/yaml; charset=utf-8", self.mihomo_export()
        if path == "/status":
            return 200, "application/json", json.dumps(self.status(), indent=2)
        return 404, "text/plain", "not found\n"

    async def start(self) -> None:
        self.load_usage()
        self.read_accounts()
        await self.probe_quota()
        for inst in self.store.instances():
            acct = self.allocate_account(inst.uid, inst.mode, inst.protocol)
            if acct is None:
                inst.error = "no free account with quota"
                self.instances[inst.uid] = inst
                log(f"restore {inst.uid}: {inst.error}")
                continue
            inst.account = acct
            inst.error = ""
            self.instances[inst.uid] = inst
            front = self._spawn_front(inst)
            await front.start()
            log(f"restore {inst.uid} → :{inst.public_port} ({acct.username})")

    async def main_loop(self) -> None:
        while True:
            try:
                self.read_accounts()
                await self.probe_quota()
                self.save_usage()
            except Exception as exc:  # noqa: BLE001
                log(f"loop error: {exc}")
            await asyncio.sleep(self.args.poll_interval)

    def load_usage(self) -> None:
        try:
            with open(self.usage_file, encoding="utf-8") as fh:
                self.usage = {k: float(v) for k, v in json.load(fh).items()}
        except (OSError, ValueError, TypeError):
            self.usage = {}

    def save_usage(self) -> None:
        tmp = self.usage_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.usage, fh, indent=1, sort_keys=True)
        os.replace(tmp, self.usage_file)


class Handler(BaseHTTPRequestHandler):
    wrapper: Wrapper = None            # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log("http " + (fmt % args))

    def _respond(self, code: int, ctype: str, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.wrapper.handle(parsed.path, query), self.wrapper.loop)
            code, ctype, body = future.result(timeout=120)
        except Exception as exc:  # noqa: BLE001
            log(f"request failed: {exc}")
            code, ctype, body = 500, "text/plain", f"{exc}\n"
        self._respond(code, ctype, body)

    do_GET = _dispatch
    do_POST = _dispatch
    do_DELETE = _dispatch


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="ipv.rent trial proxy pool")
    ap.add_argument("--accounts", default=DEFAULT_ACCOUNTS,
                    help="ipv-register accounts.jsonl (read every cycle)")
    ap.add_argument("--proxies", default=DEFAULT_PROXIES,
                    help="optional proxies.txt seed (no quota probe)")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    ap.add_argument("--bind-host", default="127.0.0.1",
                    help="address the API and the public ports listen on")
    ap.add_argument("--advertise-host", default="",
                    help="host written into the subscription (default: bind-host)")
    ap.add_argument("--port-base", type=int, default=PORT_BASE,
                    help="first public port handed to a client")
    ap.add_argument("--api-port", type=int, default=8097)
    ap.add_argument("--poll-interval", type=float, default=300.0,
                    help="seconds between account reload + quota probe")
    ap.add_argument("--rotate-below-mb", type=float, default=0.0,
                    help="rotate an instance when its grant is at or below this "
                         "(0: only when exhausted)")
    ap.add_argument("--rotate-after-mb", type=float, default=80.0,
                    help="rotate an instance once this boot sent that many MB "
                         "through its account (0: never rotate on local usage)")
    ap.add_argument("--allow-unprobed", action="store_true",
                    help="hand out seed accounts whose quota was never probed")
    args = ap.parse_args(argv)

    os.makedirs(args.log_dir, exist_ok=True)
    os.chmod(args.log_dir, 0o700)
    if os.path.exists(args.db):
        os.chmod(args.db, 0o600)

    wrapper = Wrapper(args)
    loop = asyncio.new_event_loop()
    wrapper.loop = loop
    asyncio.set_event_loop(loop)

    Handler.wrapper = wrapper
    server = ThreadingHTTPServer((args.bind_host, args.api_port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"api on http://{args.bind_host}:{args.api_port}")

    stop = threading.Event()

    def _stop(*_):
        # Hard exit: the loop may be blocked in a 300 s sleep, and the
        # supervisor restarts this process anyway.
        os._exit(0)

    async def run() -> None:
        await wrapper.start()
        main = asyncio.gather(wrapper.main_loop(), wrapper.supervise())
        stopper = asyncio.ensure_future(
            asyncio.get_running_loop().run_in_executor(None, stop.wait))
        try:
            await asyncio.wait({main, stopper},
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            main.cancel()
            stopper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await main
    try:
        loop.run_until_complete(run())
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.shutdown()
        wrapper.save_usage()
        for front in list(wrapper.fronts.values()):
            with contextlib.suppress(Exception):
                loop.run_until_complete(front.close())
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())