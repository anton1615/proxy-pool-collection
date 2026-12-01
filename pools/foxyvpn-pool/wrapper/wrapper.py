#!/usr/bin/env python3
"""foxyvpn pool wrapper.

Hands out one dedicated Mozilla VPN exit per client.  A client asks for a
node with a name of its own choosing, the wrapper starts a foxyvpn instance
for it, and the client talks to a stable local port for as long as it wants.

Design notes
------------
The wrapper never changes foxyvpn: it only starts the binary and talks to
Guardian for the quota bookkeeping.

Each client gets two ports:

  public   20000+  the tailnet address the client connects to; stable for
                   the life of the client, so a mihomo subscription that
                   points at it never goes stale.
  internal 30000+  foxyvpn's own SOCKS5 listener, bound to 127.0.0.1.

A small TCP relay sits in front of the internal port.  It terminates the
client handshake — SOCKS5 or HTTP CONNECT — and then moves bytes, because
SOCKS5 carries one tunnel per TCP connection, so each client connection is
independent of every other one.  That is what makes a swap invisible: a
replacement foxyvpn is started and warmed up, the relay is pointed at it, and
the previous instance is retired only once the connections it already carries
have drained.

Account supply
--------------
`pool.txt` holds the pre-provisioned FxA session tokens, one per line; the
optional `auth/*.json` files hold whatever metadata you keep about them (a
`session_token` plus any fields you find useful -- `uid`, `email`, `quota`;
everything else in them is ignored). Both are read again on every poll
cycle, so tokens added to the pool later are picked up automatically.

Optional web UI
---------------
`--ui-token <secret>` serves a dashboard at `/<secret>/`: every node with its
name, port, country, relays and proxy-pass state, plus create /
switch-country / delete buttons.  That prefix is an alias for every API path
too, so the page can use relative URLs; the bare paths keep working, and
without the flag no UI is served.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_POOL = os.path.join(HERE, "pool.txt")
DEFAULT_AUTH_DIR = os.path.join(HERE, "auth")
DEFAULT_POOL_DIR = os.path.join(HERE, "pools")
DEFAULT_DB = os.path.join(HERE, "db.sqlite")
# Deployments differ on where the venv sits; FOXYVPN_BIN wins when set.
FOXYVPN_BIN = (os.environ.get("FOXYVPN_BIN", "").strip()
               or os.path.join(os.path.dirname(HERE), ".venv", "bin", "foxyvpn"))

PUBLIC_PORT_BASE = 20000
INTERNAL_PORT_BASE = 30000
TOKENS_PER_INSTANCE = 5
ROTATE_QUOTA_FRACTION = 0.05      # rotate once even the best token is under 5%
DRAIN_TIMEOUT = 300.0             # seconds to wait for the old backend to drain
KILL_RESP_GRACE = float(os.environ.get("KILL_RESP_GRACE", 15))   # rotate 後,上游已回完的閒置連線靜默幾秒就斬
KILL_REQ_GRACE = float(os.environ.get("KILL_REQ_GRACE", 30))     # 請求已送、等首位元組的連線保留至少此秒數
PROBE_CONCURRENCY = 6
BACKEND_READY_TIMEOUT = 30.0
START_ATTEMPTS = 3                  # spawns per start; each after a death gets a fresh port
MAX_PORT_SKIPS = 20                 # taken ports to step over before spawning anyway
KILL_BACKENDS_GRACE = 5.0   # wait for old backends to release their ports
RECOVERY_BACKOFF = (15.0, 60.0, 180.0, 300.0)  # delay before the next attempt, by attempt count
RECOVERY_STABLE_SECONDS = 300.0                # a replacement must live this long to reset backoff
HEAL_COOLDOWN_SECONDS = 300.0                  # per-instance minimum between token heals
RECOVERY_PROBE_TIMEOUT = 10.0                  # bound on the pre-respawn token probe
RESERVED_PATHS = {"register", "delete", "sub", "list-servers", "status",
                  "country", "ui-state", "favicon.ico"}


# ── web UI ──────────────────────────────────────────────────────────────────
#
# Served at /<ui-token>/.  The page only talks to the same origin with
# relative URLs, so it works under whatever token prefix was configured; all
# user-supplied text (uids) goes in through textContent, never innerHTML.

UI_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>foxyvpn 節點</title>
<style>
:root{
  --bg:#0f1115; --fg:#e8eaf0; --muted:#8b93a7; --line:#232838; --card:#161a24;
  --accent:#4da3ff; --ok:#3ecf8e; --warn:#d8a93b; --err:#e5544b;
}
@media (prefers-color-scheme:light){
  :root{--bg:#f5f6fa;--fg:#161a22;--muted:#5d6577;--line:#e1e4ec;--card:#fff;
        --accent:#1f6feb;--ok:#17945c;--warn:#96690b;--err:#c0342c}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
     font:14px/1.5 system-ui,-apple-system,"Segoe UI","Noto Sans TC",sans-serif}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;
       justify-content:space-between;padding:18px 22px;border-bottom:1px solid var(--line)}
h1{margin:0;font-size:18px;font-weight:650}
.sub{color:var(--muted);font-size:12px}
#chips{display:flex;flex-wrap:wrap;gap:8px;padding:14px 22px 0}
.chip{border:1px solid var(--line);background:var(--card);border-radius:999px;
      padding:3px 11px;font-size:12px;color:var(--muted)}
.chip b{color:var(--fg);font-weight:600;margin-left:4px}
main{padding:14px 22px 48px}
#list{display:grid;grid-template-columns:repeat(auto-fill,minmax(330px,1fr));gap:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
      padding:14px 16px;display:flex;flex-direction:column;gap:8px}
.card-top{display:flex;align-items:center;justify-content:space-between;gap:8px}
.uid{font-weight:650;font-size:15px;overflow-wrap:anywhere}
.badge{font-size:11px;padding:2px 8px;border-radius:999px;
       border:1px solid currentColor;white-space:nowrap}
.badge.ok{color:var(--ok)} .badge.warn{color:var(--warn)} .badge.err{color:var(--err)}
.row{display:flex;gap:10px;align-items:baseline;font-size:13px}
.row .k{color:var(--muted);flex:0 0 74px}
.row .v{overflow-wrap:anywhere}
code,.mono{font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
button{font:inherit;border-radius:8px;border:1px solid var(--line);
       background:transparent;color:var(--fg);padding:6px 12px;cursor:pointer}
button:hover{border-color:var(--accent);color:var(--accent)}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
button.primary:hover{filter:brightness(1.08);color:#fff}
button.danger{color:var(--err);border-color:var(--err)}
button.danger:hover{background:var(--err);color:#fff}
button.link{padding:0;border:0;background:none;color:var(--accent);text-align:left}
button.link:hover{text-decoration:underline}
button[disabled]{opacity:.5;cursor:default}
.card-actions{display:flex;gap:8px;margin-top:4px}
.empty{color:var(--muted);padding:28px;text-align:center;
       border:1px dashed var(--line);border-radius:12px}
dialog{border:1px solid var(--line);border-radius:14px;background:var(--card);
       color:var(--fg);padding:18px 20px;width:min(430px,92vw)}
dialog::backdrop{background:rgba(0,0,0,.5)}
dialog h2{margin:0 0 10px;font-size:15px}
dialog p{margin:0 0 14px;color:var(--muted);overflow-wrap:anywhere}
dialog label{display:block;font-size:12px;color:var(--muted);margin:12px 0 4px}
dialog input,dialog select{width:100%;padding:8px 10px;border-radius:8px;
       border:1px solid var(--line);background:var(--bg);color:var(--fg);font:inherit}
.dlg-actions{display:flex;gap:8px;justify-content:flex-end;margin-top:18px}
#toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%);
       background:var(--card);border:1px solid var(--line);border-radius:10px;
       padding:9px 14px;font-size:13px;box-shadow:0 8px 26px rgba(0,0,0,.25);
       opacity:0;pointer-events:none;transition:opacity .18s;max-width:90vw}
#toast.show{opacity:1}
#toast.err{color:var(--err);border-color:var(--err)}
#busy{position:fixed;inset:0;background:rgba(0,0,0,.45);display:none;
      place-items:center;z-index:20}
#busy.show{display:grid}
#busy span{background:var(--card);border:1px solid var(--line);border-radius:12px;
           padding:14px 20px;font-size:13px}
</style>
</head>
<body>
<header>
  <div><h1>foxyvpn 節點</h1><div class="sub" id="hostline"></div></div>
  <div style="display:flex;gap:8px">
    <button id="refresh">重新整理</button>
    <button id="add" class="primary">新增節點</button>
  </div>
</header>
<div id="chips"></div>
<main><div id="list"></div></main>
<div id="busy"><span id="busytext">處理中…</span></div>
<div id="toast"></div>

<dialog id="dlg-add">
  <h2>新增節點</h2>
  <label for="add-uid">名稱 (uid)</label>
  <input id="add-uid" placeholder="例如 laptop" autocomplete="off" spellcheck="false">
  <label for="add-country">國家</label>
  <select id="add-country"></select>
  <div class="dlg-actions">
    <button data-close>取消</button>
    <button class="primary" id="add-ok">建立</button>
  </div>
</dialog>

<dialog id="dlg-country">
  <h2>切換國家</h2>
  <p id="cc-who"></p>
  <label for="cc-sel">國家</label>
  <select id="cc-sel"></select>
  <div class="dlg-actions">
    <button data-close>取消</button>
    <button class="primary" id="cc-ok">切換</button>
  </div>
</dialog>

<dialog id="dlg-del">
  <h2>刪除節點</h2>
  <p id="del-who"></p>
  <div class="dlg-actions">
    <button data-close>取消</button>
    <button class="danger" id="del-ok">確定刪除</button>
  </div>
</dialog>

<script>
"use strict";
const BASE = location.pathname.slice(-1) === "/" ? location.pathname : location.pathname + "/";
let S = null, target = null, toastTimer = 0;
const $ = s => document.querySelector(s);

function el(tag, props, ...kids) {
  const n = document.createElement(tag);
  if (props) for (const k in props) {
    const v = props[k];
    if (v == null) continue;
    if (k === "class") n.className = v;
    else if (k === "onclick") n.addEventListener("click", v);
    else n[k] = v;
  }
  for (const kid of kids) if (kid != null && kid !== false) {
    n.append(kid.nodeType ? kid : String(kid));
  }
  return n;
}

async function api(action, params) {
  const u = new URL(BASE + action, location.href);
  for (const k in (params || {})) if (params[k] != null) u.searchParams.set(k, params[k]);
  const r = await fetch(u, {cache: "no-store"});
  const t = await r.text();
  if (!r.ok) throw new Error(t.trim() || ("HTTP " + r.status));
  try { return JSON.parse(t); } catch { return t; }
}

function toast(msg, err) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "show" + (err ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = ""; }, 4200);
}

function busy(on, text) {
  $("#busytext").textContent = text || "處理中…";
  $("#busy").classList.toggle("show", !!on);
}

function fmtDur(sec) {
  if (sec == null || isNaN(sec)) return "—";
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  if (h) return h + "h" + String(m).padStart(2, "0") + "m";
  if (m) return m + "m" + String(s).padStart(2, "0") + "s";
  return s + "s";
}

function countryLabel(i) {
  if (i.upstream) return "自訂 " + i.upstream;
  if (!i.country) return "自動 (REC)";
  const name = S.countries[i.country];
  return name ? name + " (" + i.country + ")" : i.country;
}

function fillCountries(sel) {
  sel.textContent = "";
  sel.append(el("option", {value: ""}, "自動 (REC)"));
  const codes = Object.keys(S.countries || {})
    .sort((a, b) => S.countries[a].localeCompare(S.countries[b]));
  for (const code of codes) {
    sel.append(el("option", {value: code}, S.countries[code] + " (" + code + ")"));
  }
}

async function copy(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已複製 " + text);
  } catch { toast(text); }
}

function card(i) {
  const socks = "socks5://" + (S.host || location.hostname) + ":" + i.port;
  const state = !i.backend_alive ? ["err", "後端離線"]
    : i.accepting === false ? ["warn", "暫停接受：" + (i.reason || "draining")]
    : ["ok", "運作中"];
  const row = (k, v) => el("div", {class: "row"},
    el("span", {class: "k"}, k), el("span", {class: "v"}, v));
  return el("div", {class: "card"},
    el("div", {class: "card-top"},
      el("div", {class: "uid"}, i.uid),
      el("span", {class: "badge " + state[0]}, state[1])),
    row("端口", el("code", null, String(i.port))),
    row("連線", el("button", {
      class: "link mono", title: "點擊複製", onclick: () => copy(socks)}, socks)),
    row("國家", countryLabel(i)),
    row("帳號", i.accounts + " 個"),
    row("連線數", String(i.relays || 0)),
    row("Proxy pass", i.seconds_until_expiry == null
      ? "—" : fmtDur(i.seconds_until_expiry) + " 後到期"),
    el("div", {class: "card-actions"},
      el("button", {onclick: () => openCountry(i)}, "切換國家"),
      el("button", {class: "danger", onclick: () => openDelete(i)}, "刪除")));
}

function render() {
  $("#hostline").textContent = (S.host || location.hostname) + " · 每 15 秒自動更新";
  const chips = $("#chips");
  chips.textContent = "";
  const chip = (label, value) => chips.append(
    el("span", {class: "chip"}, label, el("b", null, String(value))));
  chip("節點", S.instances.length);
  chip("帳號空閒", S.accounts.free);
  chip("已分配", S.accounts.assigned);
  chip("失效", S.accounts.dead);
  chip("隔離", S.accounts.quarantined);
  const list = $("#list");
  list.textContent = "";
  if (!S.instances.length) {
    list.append(el("div", {class: "empty"}, "目前沒有節點。按右上角「新增節點」建立一個。"));
    return;
  }
  for (const i of S.instances) list.append(card(i));
}

async function refresh() {
  try {
    S = await api("ui-state");
    render();
  } catch (e) {
    toast("載入失敗：" + e.message, true);
  }
}

function openCountry(i) {
  target = i;
  $("#cc-who").textContent =
    i.uid + "：公開端口 " + i.port + " 不變，既有連線會在背景 drain 後才斷。";
  fillCountries($("#cc-sel"));
  $("#cc-sel").value = i.country || "";
  $("#dlg-country").showModal();
}

function openDelete(i) {
  target = i;
  $("#del-who").textContent =
    "確定要刪除「" + i.uid + "」？會停止它的 foxyvpn、釋放帳號與端口 " +
    i.port + "，無法復原。";
  $("#dlg-del").showModal();
}

$("#refresh").onclick = refresh;
$("#add").onclick = () => {
  $("#add-uid").value = "";
  fillCountries($("#add-country"));
  $("#dlg-add").showModal();
  setTimeout(() => $("#add-uid").focus(), 30);
};
document.querySelectorAll("[data-close]").forEach(b => {
  b.onclick = () => b.closest("dialog").close();
});

$("#add-ok").onclick = async () => {
  const uid = $("#add-uid").value.trim();
  if (!uid) { toast("請填節點名稱", true); return; }
  const country = $("#add-country").value;
  $("#dlg-add").close();
  busy(true, "正在建立「" + uid + "」…");
  try {
    await api("register", {uid, country});
    toast("已建立 " + uid);
  } catch (e) { toast("建立失敗：" + e.message, true); }
  finally { busy(false); refresh(); }
};

$("#cc-ok").onclick = async () => {
  if (!target) return;
  const uid = target.uid, country = $("#cc-sel").value;
  $("#dlg-country").close();
  busy(true, "切換「" + uid + "」到 " + (country || "自動") + "…");
  try {
    await api("country", {uid, country});
    toast(uid + " 已切換到 " + (country || "自動"));
  } catch (e) { toast("切換失敗：" + e.message, true); }
  finally { busy(false); refresh(); }
};

$("#del-ok").onclick = async () => {
  if (!target) return;
  const uid = target.uid;
  $("#dlg-del").close();
  busy(true, "刪除「" + uid + "」…");
  try {
    await api("delete", {uid});
    toast("已刪除 " + uid);
  } catch (e) { toast("刪除失敗：" + e.message, true); }
  finally { busy(false); refresh(); }
};

refresh();
setInterval(() => {
  if (!document.querySelector("dialog[open]")) refresh();
}, 15000);
</script>
</body>
</html>
"""


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def _serves(accounts: dict[str, Account], token: str, uid: str) -> bool:
    """True when this token is assigned to that instance and still usable."""
    account = accounts.get(token)
    return (account is not None and account.state == "assigned"
            and account.assigned_to == uid)


def safe_name(uid: str) -> str:
    """A filesystem-safe, collision-free name for a client identifier."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", uid)[:40] or "client"
    return f"{stem}-{hashlib.sha1(uid.encode()).hexdigest()[:8]}"


# ── observability ──────────────────────────────────────────────────────────
# ipp.log lines carry no date and foxyvpn's own output used to go to
# /dev/null, so a dead port could not be traced back to its cause.  Every
# lifecycle fact now lands in one append-only JSONL with a full UTC
# timestamp: each spawn (with the caller's reason), each process exit (the
# second it happens, with its code), what each front saw (dial refused,
# SOCKS reply timeout, request sent but nothing came back) and each probe
# cycle; an exit also schedules the replacement of that backend.

SOCKS_REPLY_TIMEOUT = 25.0
CLIENT_REQUEST_TIMEOUT = 60.0
BACKEND_DIAL_TIMEOUT = 20.0
EVENTS_MAX_BYTES = 5 * 1024 * 1024
BACKEND_LOG_MAX_BYTES = 2 * 1024 * 1024
BACKEND_LOG_KEEP_BYTES = 256 * 1024
EXIT_POLL_SECONDS = 1.0
FRONT_SUMMARY_SECONDS = 60.0


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _rotate_if_big(path: str, max_bytes: int, keep_bytes: int) -> None:
    """Keep the tail of an oversized log in path + ".1", then truncate.

    The writer holds the file open in append mode, so renaming would only
    move its handle along; truncating makes its next line start over."""
    try:
        if os.path.getsize(path) <= max_bytes:
            return
        with open(path, "rb") as fh:
            fh.seek(-keep_bytes, os.SEEK_END)
            tail = fh.read()
    except OSError:
        return
    try:
        with open(path + ".1", "wb") as fh:
            fh.write(tail)
        os.truncate(path, 0)
    except OSError:
        pass


class EventLog:
    """Append-only JSONL, one os.write per event so API threads and the
    event loop never interleave lines.  A broken sink disables itself
    instead of taking the data path down with it."""

    def __init__(self, path: str | None):
        self.path = path
        self._fd: int | None = None
        self._open()

    def _open(self) -> None:
        self._fd = None
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        except OSError as exc:
            log(f"event log disabled: {exc!r}")

    def emit(self, ev: str, **fields: Any) -> None:
        if self._fd is None:
            return
        rec = {"ts": _iso(time.time()), "ev": ev, **fields}
        try:
            os.write(self._fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode())
        except OSError as exc:
            log(f"event log disabled: {exc!r}")
            os.close(self._fd)
            self._fd = None

    def rotate_if_big(self) -> None:
        if self._fd is None:
            return
        try:
            if os.path.getsize(self.path) <= EVENTS_MAX_BYTES:
                return
            os.replace(self.path, self.path + ".1")
        except OSError:
            return
        os.close(self._fd)
        self._open()


EVENTS = EventLog(None)


# ── state ───────────────────────────────────────────────────────────────────

@dataclass
class Account:
    token: str
    email: str = ""
    uid: str = ""
    quota_max: int = 0
    quota_left: int = 0
    quota_reset: str = ""
    state: str = "free"          # free | assigned | dead | quarantined
    assigned_to: str = ""


@dataclass
class Instance:
    uid: str
    public_port: int
    internal_port: int
    country: str = ""
    proxy: str = ""
    tokens: list[str] = field(default_factory=list)
    created_at: float = 0.0
    rotated_at: float = 0.0
    backend: Any = None          # Backend
    front: Any = None            # Front


class Store:
    """SQLite state.  Only ever touched from the event loop thread."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                token       TEXT PRIMARY KEY,
                email       TEXT NOT NULL DEFAULT '',
                uid         TEXT NOT NULL DEFAULT '',
                quota_max   INTEGER NOT NULL DEFAULT 0,
                quota_left  INTEGER NOT NULL DEFAULT 0,
                quota_reset TEXT NOT NULL DEFAULT '',
                state       TEXT NOT NULL DEFAULT 'free',
                assigned_to TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS instances (
                uid           TEXT PRIMARY KEY,
                public_port   INTEGER NOT NULL UNIQUE,
                internal_port INTEGER NOT NULL,
                country       TEXT NOT NULL DEFAULT '',
                proxy         TEXT NOT NULL DEFAULT '',
                tokens        TEXT NOT NULL DEFAULT '[]',
                created_at    REAL NOT NULL DEFAULT 0,
                rotated_at    REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meta (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.db.commit()

    def next_port(self, key: str, base: int) -> int:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        nxt = int(row["value"]) if row else base
        self.db.execute(
            "INSERT INTO meta(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(nxt + 1)))
        self.db.commit()
        return nxt

    def accounts(self) -> list[Account]:
        rows = self.db.execute("SELECT * FROM accounts").fetchall()
        return [Account(token=r["token"], email=r["email"], uid=r["uid"],
                        quota_max=r["quota_max"], quota_left=r["quota_left"],
                        quota_reset=r["quota_reset"], state=r["state"],
                        assigned_to=r["assigned_to"]) for r in rows]

    def account(self, token: str) -> Account | None:
        row = self.db.execute("SELECT * FROM accounts WHERE token=?", (token,)).fetchone()
        if row is None:
            return None
        return Account(token=row["token"], email=row["email"], uid=row["uid"],
                       quota_max=row["quota_max"], quota_left=row["quota_left"],
                       quota_reset=row["quota_reset"], state=row["state"],
                       assigned_to=row["assigned_to"])

    def probed_tokens(self) -> set[str]:
        rows = self.db.execute("SELECT token FROM accounts WHERE quota_max > 0")
        return {r["token"] for r in rows}

    def upsert_account(self, account: Account) -> None:
        self.db.execute(
            "INSERT INTO accounts(token,email,uid,quota_max,quota_left,quota_reset,state,assigned_to)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(token) DO UPDATE SET email=excluded.email, uid=excluded.uid",
            (account.token, account.email, account.uid, account.quota_max,
             account.quota_left, account.quota_reset, account.state, account.assigned_to))
        self.db.commit()

    def set_account_state(self, token: str, state: str, assigned_to: str = "") -> None:
        self.db.execute("UPDATE accounts SET state=?, assigned_to=? WHERE token=?",
                        (state, assigned_to, token))
        self.db.commit()

    def quarantine_dead(self) -> int:
        """Move every dead account into quarantine.

        A dead token has no way out otherwise: probe_quota skips quarantined
        accounts but keeps re-probing dead ones, so they are marked dead again
        every cycle and never leave the state. Quarantined tokens are never
        allocated and never probed, so this is the sink that keeps the pool
        from filling up with dead rows.
        """
        cur = self.db.execute(
            "UPDATE accounts SET state='quarantined', assigned_to='' "
            "WHERE state='dead'")
        self.db.commit()
        return cur.rowcount

    def set_account_quota(self, token: str, quota_max: int, quota_left: int,
                          quota_reset: str) -> None:
        self.db.execute(
            "UPDATE accounts SET quota_max=?, quota_left=?, quota_reset=?,"
            # zero quota is a rotating budget, not a revocation: left<=0 must
            # stay free (allocate_tokens filters it) so X-Quota-Reset can bring
            # it back.  Only a failed probe means the account is really dead.
            " state=CASE WHEN state='quarantined' THEN 'quarantined'"
            "            WHEN ?<=0 THEN 'free'"
            "            WHEN state='dead' THEN 'free' ELSE state END WHERE token=?",
            (quota_max, quota_left, quota_reset, quota_left, token))
        self.db.commit()

    def instances(self) -> list[Instance]:
        rows = self.db.execute("SELECT * FROM instances").fetchall()
        return [Instance(uid=r["uid"], public_port=r["public_port"],
                         internal_port=r["internal_port"], country=r["country"],
                         proxy=r["proxy"], tokens=json.loads(r["tokens"]),
                         created_at=r["created_at"], rotated_at=r["rotated_at"])
                for r in rows]

    def instance(self, uid: str) -> Instance | None:
        for inst in self.instances():
            if inst.uid == uid:
                return inst
        return None

    def put_instance(self, inst: Instance) -> None:
        self.db.execute(
            "INSERT INTO instances(uid,public_port,internal_port,country,proxy,tokens,created_at,rotated_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(uid) DO UPDATE SET public_port=excluded.public_port,"
            " internal_port=excluded.internal_port, country=excluded.country,"
            " proxy=excluded.proxy, tokens=excluded.tokens,"
            " created_at=excluded.created_at, rotated_at=excluded.rotated_at",
            (inst.uid, inst.public_port, inst.internal_port, inst.country, inst.proxy,
             json.dumps(inst.tokens), inst.created_at, inst.rotated_at))
        self.db.commit()

    def delete_instance(self, uid: str) -> None:
        self.db.execute("DELETE FROM instances WHERE uid=?", (uid,))
        self.db.commit()


# ── TCP relay ───────────────────────────────────────────────────────────────

async def _socks5_dial(br, bw, host: str, port: int) -> str | None:
    """Drive the inner SOCKS5 handshake.  None once connected, else why it
    failed: a backend that never answers (reply timeout) is a different
    failure from one that answers "no", and from a dead one."""
    try:
        bw.write(b"\x05\x01\x00")
        await bw.drain()
        r = await asyncio.wait_for(br.readexactly(2), timeout=SOCKS_REPLY_TIMEOUT)
    except asyncio.TimeoutError:
        return "greet_timeout"
    except Exception:
        return "backend_lost"
    if r[0] != 5:
        return "greet_bad"
    hb = host.encode()
    if len(hb) > 255:
        return "host_too_long"
    try:
        bw.write(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + struct.pack("!H", port))
        await bw.drain()
        r2 = await asyncio.wait_for(br.readexactly(10), timeout=SOCKS_REPLY_TIMEOUT)
    except asyncio.TimeoutError:
        return "connect_timeout"
    except Exception:
        return "backend_lost"
    return None if r2[1] == 0 else f"refused:{r2[1]}"


async def _http_bridge(reader, writer, br, bw, entry=None) -> str | None:
    """Bridge the client's proxy handshake onto the backend's SOCKS5.
    None once tunnelled, else why it failed."""
    def drop(reason):
        for w in (writer, bw):
            with contextlib.suppress(Exception):
                w.close()
        return reason
    def touch(upstream):
        if entry is not None:
            entry["last_up" if upstream else "last_down"] = time.monotonic()
    try:
        first = await asyncio.wait_for(reader.readexactly(1), timeout=CLIENT_REQUEST_TIMEOUT)
        touch(False)
    except asyncio.TimeoutError:
        return drop("client_silent")
    except Exception:
        return drop("client_gone")
    if first == b"\x05":
        try:
            nm = (await asyncio.wait_for(reader.readexactly(1), timeout=CLIENT_REQUEST_TIMEOUT))[0]
            await asyncio.wait_for(reader.readexactly(nm), timeout=CLIENT_REQUEST_TIMEOUT)
            touch(False)
            writer.write(b"\x05\x00"); await writer.drain()
            req = await asyncio.wait_for(reader.readexactly(4), timeout=CLIENT_REQUEST_TIMEOUT)
            touch(False)
            if req[1] != 1:
                raise ValueError("connect only")
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(await reader.readexactly(4))
            elif atyp == 3:
                n = (await reader.readexactly(1))[0]
                host = (await reader.readexactly(n)).decode("utf-8", "replace")
            else:
                host = socket.inet_ntop(socket.AF_INET6, await reader.readexactly(16))
            port = struct.unpack("!H", await reader.readexactly(2))[0]
            reason = await _socks5_dial(br, bw, host, port)
            if reason:
                writer.write(b"\x05\x05\x00\x01" + b"\x00" * 6)
                with contextlib.suppress(Exception):
                    await writer.drain()
                return drop(reason)
            writer.write(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0") + struct.pack("!H", 0))
            await writer.drain()
        except Exception:
            return drop("socks5_handshake_failed")
    elif first in (b"C", b"c"):
        try:
            buf = first
            deadline = time.monotonic() + 60     # 交握的總期限,不只 per-read
            while b"\r\n\r\n" not in buf:
                if len(buf) > 32768:
                    raise ValueError("headers too large")
                if time.monotonic() > deadline:
                    raise ValueError("handshake timeout")
                more = await asyncio.wait_for(reader.read(4096), timeout=CLIENT_REQUEST_TIMEOUT)
                if not more:
                    raise ValueError("truncated")
                buf += more
            touch(False)
            req_line = buf.split(b"\r\n", 1)[0].decode("latin1")
            parts = req_line.split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                raise ValueError("not CONNECT")
            host, _, port_s = parts[1].rpartition(":")
            host = host.strip("[]")     # CONNECT [::1]:443
            reason = await _socks5_dial(br, bw, host, int(port_s))
            if reason:
                raise ValueError(reason)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            left = buf.split(b"\r\n\r\n", 1)[1]
            if left:
                bw.write(left); await bw.drain()
        except ValueError as exc:
            reason = str(exc)
        except Exception:
            reason = "connect_handshake_failed"
        else:
            return None
        with contextlib.suppress(Exception):
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
        return drop(reason)
    else:
        with contextlib.suppress(Exception):
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        return drop("not_proxy")
    return None


class Front:
    """A stable public port that relays to the current backend.

    Each accepted connection is bound to the backend that was current when it
    arrived, so retiring a backend does not disturb the connections it
    already carries.
    """

    def __init__(self, host: str, port: int, uid: str = ""):
        self.host = host
        self.port = port
        self.uid = uid
        self.backend: tuple[str, int] | None = None
        self._server: asyncio.AbstractServer | None = None
        self._relays: dict[int, dict] = {}
        self._next_id = 0
        self._win: dict[str, int] = {"accepted": 0, "bridged": 0}
        self._last_emit = time.monotonic() - FRONT_SUMMARY_SECONDS

    def _count(self, key: str) -> None:
        """Count one connection outcome.  Failures are published at most once
        a minute per front, so an outage leaves one summary line instead of
        one per client retry; the first after a quiet minute goes out at once."""
        self._win[key] = self._win.get(key, 0) + 1
        if key not in ("accepted", "bridged") and time.monotonic() - self._last_emit >= FRONT_SUMMARY_SECONDS:
            self._emit()

    def _emit(self) -> None:
        win, self._win = self._win, {"accepted": 0, "bridged": 0}
        self._last_emit = time.monotonic()
        fail = {k: v for k, v in win.items() if k not in ("accepted", "bridged")}
        if fail:
            EVENTS.emit("front", uid=self.uid, port=self.port,
                        backend="%s:%s" % self.backend if self.backend else None,
                        accepted=win["accepted"], bridged=win["bridged"], fail=fail)

    def flush_stats(self) -> None:
        """Publish failures still inside the minute (the wrapper ticks this)."""
        if (self._win.keys() - {"accepted", "bridged"}
                and time.monotonic() - self._last_emit >= FRONT_SUMMARY_SECONDS):
            self._emit()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        log(f"front listening on {self.host}:{self.port}")

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    def point_at(self, backend: tuple[str, int]) -> None:
        self.backend = backend

    def relay_count(self, backend: tuple[str, int]) -> int:
        return sum(1 for r in self._relays.values() if r["backend"] == backend)

    def total_relays(self) -> int:
        return len(self._relays)

    def kill_idle(self, backend: tuple[str, int], grace_req: float, grace_resp: float) -> int:
        """Close conns on `backend` idle past their grace; return how many.

        last_up is the last upstream→client byte (response / streamed tokens),
        last_down the last client→upstream byte (request). An idle pooled conn
        is silent both ways, so it is cut after grace_resp and the next request
        re-dials onto the new backend. A request still waiting for its first
        byte keeps last_down fresh and is protected for grace_req.
        """
        now = time.monotonic()
        killed = 0
        for r in list(self._relays.values()):
            if r["backend"] != backend:
                continue
            req_idle = now - r["last_down"]
            resp_idle = now - r["last_up"]
            if req_idle < grace_req:
                continue
            if resp_idle < grace_resp:
                continue
            killed += 1
            for w in r["writers"]:
                if w is None:
                    continue          # 還在 dial 的連線:沒有 socket 可關
                with contextlib.suppress(Exception):
                    w.close()
        return killed

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._count("accepted")
        backend = self.backend
        if backend is None:
            self._count("no_backend")
            writer.close()
            return
        self._next_id += 1
        relay_id = self._next_id
        # 先登記再 dial:dial 期間的連線也必須被 retire 的 relay_count 看見,
        # 否則剛好被換掉的 backend 會在 dial 完成前就被停掉。
        entry = {"backend": backend, "last_up": time.monotonic(),
                 "last_down": time.monotonic(), "writers": (writer, None),
                 "up": 0, "down": 0}
        self._relays[relay_id] = entry
        br = bw = None
        deadline = time.monotonic() + BACKEND_DIAL_TIMEOUT
        while time.monotonic() < deadline:
            try:
                br, bw = await asyncio.wait_for(
                    asyncio.open_connection(*backend), timeout=3.0)
                break
            except (OSError, asyncio.TimeoutError):
                await asyncio.sleep(0.3)
        if br is None or bw is None:
            self._relays.pop(relay_id, None)
            self._count("backend_dial_failed")
            writer.close()
            return
        entry["writers"] = (writer, bw)
        reason = await _http_bridge(reader, writer, br, bw, entry)
        if reason is not None:
            self._relays.pop(relay_id, None)
            self._count(reason)
            return
        self._count("bridged")
        try:
            await asyncio.gather(self._pipe(reader, bw, entry, False),
                                 self._pipe(br, writer, entry, True),
                                 return_exceptions=True)
        finally:
            self._relays.pop(relay_id, None)
            for w in (writer, bw):
                with contextlib.suppress(Exception):
                    w.close()
            if entry["up"] == 0 and entry["down"] > 0:
                self._count("no_upstream_data")

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                    entry: dict, upstream: bool) -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                # 先打戳再 drain:對方讀得慢時 drain 會阻塞,那時連線是活的
                # 不該被當成閒置。
                entry["last_up" if upstream else "last_down"] = time.monotonic()
                entry["up" if upstream else "down"] += len(data)
                writer.write(data)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()


# ── foxyvpn backend ─────────────────────────────────────────────────────────

class Backend:
    """One foxyvpn process serving one client."""

    def __init__(self, proc: subprocess.Popen, port: int, tokens: list[str]):
        self.proc = proc
        self.port = port
        self.tokens = tokens
        self.started_at = time.time()
        self.exited_at: float | None = None   # set the second the wrapper notices
        self.why = ""                         # what asked for this spawn

    def alive(self) -> bool:
        return self.proc.poll() is None

    def stop(self, timeout: float = 10.0) -> None:
        if not self.alive():
            return
        with contextlib.suppress(Exception):
            self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait(timeout=5)


# ── wrapper ─────────────────────────────────────────────────────────────────

class Wrapper:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.store = Store(args.db)
        self.instances: dict[str, Instance] = {}
        self.loop: asyncio.AbstractEventLoop | None = None
        self._probe_stats: dict[str, int] = {}
        self._quota_lock = asyncio.Lock()
        self._rotate_lock = asyncio.Lock()
        self._servers: tuple[float, dict] | None = None
        self._heal_last: dict[str, float] = {}
        self._restoring: set[str] = set()   # uids a front is being bound for
        self._swap_locks: dict[str, asyncio.Lock] = {}
        self._recovery: dict[str, dict] = {}

    # -- account supply ---------------------------------------------------

    def read_pool(self) -> list[str]:
        try:
            with open(self.args.pool, encoding="utf-8") as fh:
                return [line.strip() for line in fh
                        if line.strip() and not line.startswith("#")]
        except OSError:
            return []

    def read_metadata(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        try:
            names = os.listdir(self.args.auth_dir)
        except OSError:
            return out
        for name in names:
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.args.auth_dir, name), encoding="utf-8") as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue
            token = (rec.get("session_token") or "").strip()
            if token:
                out[token] = rec
        return out

    def refresh_accounts(self) -> int:
        """Pick up tokens that appeared in the pool since the last scan."""
        known = {a.token for a in self.store.accounts()}
        metadata = self.read_metadata()
        added = 0
        for token in self.read_pool():
            if token in known:
                continue
            rec = metadata.get(token, {})
            quota = rec.get("quota") or {}
            self.store.upsert_account(Account(
                token=token, email=rec.get("email", ""), uid=rec.get("uid", ""),
                quota_max=int(quota.get("x-quota-limit") or 0),
                quota_left=int(quota.get("x-quota-remaining") or 0),
                quota_reset=quota.get("x-quota-reset", "")))
            added += 1
        if added:
            log(f"pool grew: {added} new account(s), {len(self.store.accounts())} total")
        return added

    # -- Guardian quota ----------------------------------------------------

    async def probe_account(self, account: Account) -> None:
        from foxyvpn import fxa, guardian
        from foxyvpn.exceptions import FxaApiError

        def bump(key: str) -> None:
            self._probe_stats[key] = self._probe_stats.get(key, 0) + 1

        # Always a FRESH oauth exchange: a cached access token can outlive a
        # server-side session revocation by up to 24h, and the Guardian-stage
        # error then masks the revocation from the two-strike check below.
        oauth_errnos: list[int] = []
        for attempt in (1, 2):
            try:
                resp = await asyncio.to_thread(fxa.oauth_token, account.token)
            except FxaApiError as exc:
                # errno 110 = session token revoked.  FxA also emits spurious
                # 110s under probe bursts, so demand two consecutive fresh
                # oauth-exchange 110s before writing off.
                oauth_errnos.append(exc.errno or 0)
                bump(f"oauth_errno_{exc.errno}")
                if attempt == 1:
                    await asyncio.sleep(1.5 if exc.errno == 110 else 1.0)
                    continue
                if oauth_errnos == [110, 110]:
                    self.store.set_account_state(account.token, "dead")
                    bump("marked_dead")
                    log(f"  {account.email or account.token[:12]}: FxA session revoked (errno 110 twice), marked dead")
                else:
                    bump("oauth_transient")
                    log(f"  {account.email or account.token[:12]}: quota probe failed: {exc}")
                return
            except Exception as exc:  # noqa: BLE001
                bump("oauth_error")
                if attempt == 1:
                    await asyncio.sleep(1.0)
                    continue
                log(f"  {account.email or account.token[:12]}: quota probe failed: {exc}")
                return
            try:
                info = await asyncio.to_thread(guardian.fetch_proxy_pass,
                                               self.args.guardian, resp.access_token)
            except guardian.TokenInvalidError:
                # The entitlement may have lapsed. Re-activate it and retry
                # once before writing the account off.
                if attempt == 1:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(guardian.activate_guardian,
                                                self.args.guardian, resp.access_token)
                    continue
                self.store.set_account_state(account.token, "dead")
                bump("marked_dead")
                log(f"  {account.email or account.token[:12]}: rejected by Guardian")
                return
            except Exception as exc:  # noqa: BLE001
                bump("guardian_error")
                if attempt == 1:
                    await asyncio.sleep(1.0)
                    continue
                log(f"  {account.email or account.token[:12]}: quota probe failed: {exc}")
                return
            self.store.set_account_quota(
                account.token,
                int(info.quota_max or 0), int(info.quota_left or 0),
                info.quota_reset or "")
            bump("ok")
            return

    async def probe_quota(self) -> None:
        all_accounts = self.store.accounts()
        # A quarantined token is one the operator has written off for good:
        # do not spend two oauth exchanges per cycle re-confirming that.
        accounts = [a for a in all_accounts if a.state != "quarantined"]
        if not accounts:
            return
        self._probe_stats = {
            "quarantined_skipped": len(all_accounts) - len(accounts)}
        semaphore = asyncio.Semaphore(PROBE_CONCURRENCY)

        async def one(account: Account) -> None:
            async with semaphore:
                await self.probe_account(account)

        results = await asyncio.gather(*(one(a) for a in accounts),
                                       return_exceptions=True)
        errs = [r for r in results if isinstance(r, BaseException)]
        for r in errs[:3]:
            log(f"probe task crashed: {r!r}")
        quarantined = self._probe_stats.get("quarantined_skipped", 0)
        log(f"probe cycle: {len(accounts)} accounts ("
            f"{quarantined} quarantined),"
            f" stats={self._probe_stats}"
            + (f", crashed={len(errs)}" if errs else ""))
        EVENTS.emit("probe_cycle", n=len(accounts), stats=dict(self._probe_stats))

        # Dead tokens have no other exit: sweep them into quarantine so the
        # next cycle does not re-probe them and pool.txt stays free of them.
        swept = self.store.quarantine_dead()
        if swept:
            log(f"  quarantined {swept} dead token(s)")

    # -- allocation --------------------------------------------------------

    def allocate_tokens(self, uid: str, count: int) -> list[str]:
        """Hand out the healthiest unassigned accounts.

        An account whose quota is still unknown is handed out too: the
        figures only become known after the first probe, and refusing to
        allocate before then would leave the pool unusable.
        """
        free = [a for a in self.store.accounts()
                if a.state == "free" and (a.quota_left > 0 or a.quota_max == 0)]
        free.sort(key=lambda a: (-a.quota_left, a.email))
        chosen = free[:count]
        for account in chosen:
            self.store.set_account_state(account.token, "assigned", uid)
        return [a.token for a in chosen]

    async def heal_dead_assignments(self) -> None:
        """Replace dead tokens inside instances that still hold live ones.
        Fully-dead sets are left to check_rotations' rotate_tokens (full swap).
        Cooldown per uid keeps a failing backend from churn-looping.
        """
        for inst in list(self.instances.values()):
            if time.monotonic() - self._heal_last.get(inst.uid, 0) < HEAL_COOLDOWN_SECONDS:
                continue
            # classify, allocate and swap under one hold: a recovery that lands
            # in between would otherwise leak its fresh tokens as assigned and
            # let this swap reinstall the tokens recovery just rejected
            async with self.swap_lock(inst.uid):
                accounts = {a.token: a for a in self.store.accounts()}
                # unusable = quarantined, dead, unknown, or no longer assigned to
                # this instance (a failed swap or a successful quota probe can
                # flip it to free)
                dead = [t for t in inst.tokens if not _serves(accounts, t, inst.uid)]
                alive = [t for t in inst.tokens if t not in dead]
                if not dead or not alive:
                    continue
                self._heal_last[inst.uid] = time.monotonic()
                # dead ones are already state=dead in the store; nothing to release
                fresh = self.allocate_tokens(inst.uid, len(dead))
                tokens = alive + fresh
                log(f"  {inst.uid}: {len(dead)} dead token(s), healing with {len(fresh)} fresh")
                internal = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
                if await self._swap_backend_locked(inst, tokens, internal, why="heal") is None:
                    self._return_tokens(fresh)

    def _return_tokens(self, tokens: list[str]) -> None:
        """Hand freshly allocated but unused tokens back as free."""
        for token in tokens:
            self.store.set_account_state(token, "free")

    def release_tokens(self, tokens: list[str]) -> None:
        # Freed tokens go back to the probe/allocate loop: a bandwidth-exhausted
        # account recovers when X-Quota-Reset passes, and a revoked one is
        # written off by the two-strike probe, not by the caller that happened
        # to release it.  Quarantine here would strand both permanently.
        for token in tokens:
            if self.store.account(token) is not None:
                self.store.set_account_state(token, "free")

    def pool_file(self, uid: str) -> str:
        os.makedirs(self.args.pool_dir, exist_ok=True)
        return os.path.join(self.args.pool_dir, safe_name(uid) + ".txt")

    def write_pool_file(self, uid: str, tokens: list[str]) -> str:
        path = self.pool_file(uid)
        # foxyvpn dies outright if the FIRST token fails the FxA oauth exchange
        # (rotation only covers Guardian rejections, not FxA errno 110), so put
        # probe-verified tokens (quota known) ahead of never-probed ones.
        probed = self.store.probed_tokens()
        ordered = sorted(tokens, key=lambda t: 0 if t in probed else 1)
        with open(path, "w", encoding="utf-8") as fh:
            for token in ordered:
                fh.write(token + "\n")
        os.chmod(path, 0o600)
        return path

    # -- backends ----------------------------------------------------------

    def backend_log(self, uid: str) -> str:
        logs = os.path.join(self.args.pool_dir, "logs")
        os.makedirs(logs, exist_ok=True)
        return os.path.join(logs, safe_name(uid) + ".log")

    def rotate_backend_logs(self) -> None:
        for uid in self.instances:
            _rotate_if_big(self.backend_log(uid), BACKEND_LOG_MAX_BYTES, BACKEND_LOG_KEEP_BYTES)

    def spawn_backend(self, inst: Instance, tokens: list[str],
                      internal_port: int, why: str = "") -> Backend:
        pool_path = self.write_pool_file(inst.uid, tokens)
        cmd = [self.args.foxyvpn,
               "--session-token", pool_path,
               "--listen", f"127.0.0.1:{internal_port}",
               "--status-file", os.path.join(self.args.pool_dir,
                                             safe_name(inst.uid) + ".status.json")]
        if inst.proxy:
            cmd += ["--proxy", inst.proxy]
        elif inst.country:
            cmd += ["--country", inst.country]
        log(f"starting foxyvpn for {inst.uid}: {' '.join(cmd[1:])}")
        # foxyvpn logs to stderr with full timestamps: keep it per instance
        # (append, so a restart continues the same file) instead of /dev/null.
        log_path = self.backend_log(inst.uid)
        _rotate_if_big(log_path, BACKEND_LOG_MAX_BYTES, BACKEND_LOG_KEEP_BYTES)
        with open(log_path, "ab") as fh:
            fh.write(f"--- wrapper spawn {_iso(time.time())} why={why} port={internal_port} ---\n".encode())
            fh.flush()
            proc = subprocess.Popen(cmd, stdout=fh, stderr=fh, start_new_session=True)
        backend = Backend(proc, internal_port, tokens)
        backend.why = why
        EVENTS.emit("spawn", uid=inst.uid, why=why, pid=proc.pid, port=internal_port)
        return backend

    async def wait_ready(self, backend: Backend, timeout: float = BACKEND_READY_TIMEOUT) -> bool:
        """True once the backend accepts connections.  One that exits while
        starting (upstream hangup during setup) ends the wait at once instead
        of burning the whole timeout, and a listener that answers before this
        backend has bound its port belongs to somebody else, so it does not
        count."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", backend.port), timeout=1.0)
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                return backend.proc.poll() is None and self._owns_listener(backend.port, backend.proc.pid)
            except (OSError, asyncio.TimeoutError):
                pass
            if backend.proc.poll() is not None or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)

    @staticmethod
    def _port_free(port: int) -> bool:
        """Whether a backend can bind 127.0.0.1:port now.  The internal range
        sits inside the kernel's ephemeral range, so the source port of a
        loopback relay can be in the way."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                return False
            return True

    @staticmethod
    def _owns_listener(port: int, pid: int) -> bool:
        """Whether pid holds the listening socket on 127.0.0.1:port (Linux
        /proc)."""
        want = ":%04X" % port
        try:
            with open("/proc/net/tcp", encoding="ascii") as fh:
                inodes = {"socket:[%s]" % f[9] for f in
                          (line.split() for line in fh.readlines()[1:])
                          if f[1].endswith(want) and f[3] == "0A"}
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            return True          # no /proc to consult: the port answering is all there is
        for fd in fds:
            with contextlib.suppress(OSError):
                if os.readlink(f"/proc/{pid}/fd/{fd}") in inodes:
                    return True
        return False

    async def start_backend(self, inst: Instance, tokens: list[str], port: int,
                            why: str) -> tuple[Backend, bool]:
        """Spawn until a backend is ready, each attempt on a port nothing
        holds yet.  A backend can die while starting (upstream hangup during
        setup), which used to cost the whole ready timeout per attempt.
        Returns the last backend spawned and whether it is ready; a dead one
        is what recovery keys on."""
        backend = None
        for attempt in range(START_ATTEMPTS):
            skips = 0
            while not self._port_free(port) and skips < MAX_PORT_SKIPS:
                log(f"  {inst.uid}: port {port} is taken, trying the next one")
                port = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
                skips += 1
            backend = self.spawn_backend(inst, tokens, port, why)
            if await self.wait_ready(backend, BACKEND_READY_TIMEOUT):
                return backend, True
            backend.stop()
            log(f"  {inst.uid}: backend did not come up on port {port} "
                f"(exit code {backend.proc.poll()}), attempt {attempt + 1}/{START_ATTEMPTS}")
            if attempt + 1 < START_ATTEMPTS:
                port = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
        return backend, False

    async def retire_backend(self, inst: Instance, backend: Backend | None) -> None:
        """Wait for the old backend's connections to drain, then stop it.

        Idle conns left on the retired backend are shut after their grace so
        the client's next request has to dial again and lands on the new
        backend (new exit IP) instead of riding the old one for up to
        DRAIN_TIMEOUT. Conns still moving bytes keep it alive until done.
        """
        if backend is None:
            return
        target = ("127.0.0.1", backend.port)
        deadline = time.monotonic() + DRAIN_TIMEOUT
        hard_deadline = deadline + DRAIN_TIMEOUT   # 最多再多給一輪給還在動的串流
        while True:
            if backend.proc.poll() is not None:
                break
            if inst.front is None or inst.front.relay_count(target) == 0:
                break
            inst.front.kill_idle(target, KILL_REQ_GRACE, KILL_RESP_GRACE)
            now = time.monotonic()
            if now >= hard_deadline:
                break
            if now >= deadline:
                # 還有連線在動就延長一輪,而不是硬殺:活串流被斬掉等於回到
                # 「rotate 會中斷回覆」的老問題。
                deadline = now + DRAIN_TIMEOUT
            await asyncio.sleep(1.0)
        backend.stop()

    def swap_lock(self, uid: str) -> asyncio.Lock:
        """One lock per instance serializes every swap of its backend."""
        lock = self._swap_locks.get(uid)
        if lock is None:
            lock = self._swap_locks[uid] = asyncio.Lock()
        return lock

    async def swap_backend(self, inst: Instance, tokens: list[str],
                           internal_port: int, why: str = "swap") -> list[str] | None:
        async with self.swap_lock(inst.uid):
            return await self._swap_backend_locked(inst, tokens, internal_port, why)

    async def _swap_backend_locked(self, inst: Instance, tokens: list[str],
                                   internal_port: int, why: str = "swap") -> list[str] | None:
        """Start a replacement and move the relay over to it.

        The old instance keeps the connections it already carries; the relay
        only sends new ones to the replacement.  Returns the token set that
        was replaced, or None when the replacement did not come up; the
        caller must already hold swap_lock(inst.uid).
        """
        old = inst.backend
        replaced = list(inst.tokens)
        backend, ready = await self.start_backend(inst, tokens, internal_port, why)
        if not ready:
            log(f"  {inst.uid}: replacement failed to start, keeping the old instance")
            return None
        inst.backend = backend
        if inst.front is not None:
            inst.front.point_at(("127.0.0.1", backend.port))
        inst.tokens = tokens
        inst.internal_port = backend.port
        inst.rotated_at = time.time()
        self.store.put_instance(inst)
        asyncio.create_task(self.retire_backend(inst, old))
        return replaced

    # -- instance lifecycle -------------------------------------------------

    async def create_instance(self, uid: str, country: str = "",
                              proxy: str = "") -> Instance:
        inst = Instance(uid=uid,
                        public_port=self.store.next_port("public_port", PUBLIC_PORT_BASE),
                        internal_port=self.store.next_port("internal_port", INTERNAL_PORT_BASE),
                        country=country, proxy=proxy, created_at=time.time())
        state = self._recovery.pop(uid, None)      # a re-used uid starts fresh
        if state is not None:
            for key in ("task", "stable_task"):
                task = state.get(key)
                if task is not None:
                    task.cancel()
        tokens = self.allocate_tokens(uid, TOKENS_PER_INSTANCE)
        if len(tokens) < TOKENS_PER_INSTANCE:
            log(f"  {uid}: only {len(tokens)} free account(s) available")
        inst.tokens = tokens
        self.store.put_instance(inst)

        async with self.swap_lock(uid):
            if await self._bind_locked(inst, tokens, why="create"):
                log(f"  {uid}: ready on {self.args.bind_host}:{inst.public_port} "
                    f"({len(tokens)} accounts)")
            else:
                log(f"  {uid}: foxyvpn did not come up on port {inst.backend.port}")
            self.instances[uid] = inst
        return inst

    async def _bind_locked(self, inst: Instance, tokens: list[str], why: str) -> bool:
        """Point a fresh front at a fresh backend; caller holds the swap lock."""
        front = Front(self.args.bind_host, inst.public_port, inst.uid)
        await front.start()
        inst.front = front
        backend, ready = await self.start_backend(inst, tokens, inst.internal_port, why)
        inst.backend = backend          # a dead one is what recovery keys on
        if not ready:
            return False
        inst.internal_port = backend.port
        front.point_at(("127.0.0.1", backend.port))
        return True

    async def delete_instance(self, uid: str) -> bool:
        async with self.swap_lock(uid):
            inst = self.instances.get(uid) or self.store.instance(uid)
            if inst is None:
                return False
            if inst.front is not None:
                await inst.front.close()
            if inst.backend is not None:
                inst.backend.stop()
            self.release_tokens(inst.tokens)
            self.store.delete_instance(uid)
            self.instances.pop(uid, None)
            state = self._recovery.pop(uid, None)
            if state is not None:
                for key in ("task", "stable_task"):
                    task = state.get(key)
                    if task is not None:
                        task.cancel()
            with contextlib.suppress(OSError):
                os.remove(self.pool_file(uid))
        log(f"  {uid}: deleted, {len(inst.tokens)} account(s) released")
        return True

    async def rotate_upstream(self, uid: str, country: str = "",
                              proxy: str = "") -> bool:
        """Point a client at a different upstream without dropping it."""
        if proxy and country:
            raise ValueError("country and proxy are mutually exclusive")
        # Neither given means: fall back to the recommended (REC) server.
        inst = self.instances.get(uid)
        if inst is None:
            inst = self.store.instance(uid)
            if inst is None:
                return False
            # Startup probe still running: bring this uid up on the requested
            # upstream.  Swapping a backend nobody serves would strand it and
            # leave the caller without a tracked instance (HTTP 500).
            inst.country = country
            inst.proxy = proxy
            if await self.restore_instance(inst) is None:
                log(f"  {uid}: restore already in progress, upstream unchanged")
            return True
        inst.country = country
        inst.proxy = proxy
        internal = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
        ok = await self.swap_backend(inst, inst.tokens, internal, why="rotate_upstream") is not None
        if ok:
            what = proxy or country
            log(f"  {uid}: now using {what} (public port unchanged)")
        return ok

    async def rotate_tokens(self, inst: Instance) -> bool:
        """Give a client a fresh set of accounts."""
        tokens = self.allocate_tokens(inst.uid, TOKENS_PER_INSTANCE)
        if not tokens:
            log(f"  {inst.uid}: no free account left, keeping the current set")
            return False
        internal = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
        replaced = await self.swap_backend(inst, tokens, internal, why="rotate_tokens")
        if replaced is not None:
            self.release_tokens(replaced)
        else:
            self._return_tokens(tokens)
        return replaced is not None

    # -- rotation policy ----------------------------------------------------

    async def check_rotations(self) -> None:
        if self._rotate_lock.locked():
            return
        async with self._rotate_lock:
            for inst in list(self.instances.values()):
                if not inst.tokens:
                    continue
                accounts = {a.token: a for a in self.store.accounts()}
                best = max((accounts[t].quota_left for t in inst.tokens
                             if t in accounts), default=0)
                limit = max((accounts[t].quota_max for t in inst.tokens
                             if t in accounts), default=0)
                any_alive = any(_serves(accounts, t, inst.uid) for t in inst.tokens)
                if not any_alive or (limit and best < limit * ROTATE_QUOTA_FRACTION):
                    why = "all tokens dead" if not any_alive else f"quota low ({best}/{limit})"
                    log(f"  {inst.uid}: {why}, rotating accounts")
                    await self.rotate_tokens(inst)
                    await asyncio.sleep(1.0)

    # -- supervision --------------------------------------------------------

    async def supervise(self) -> None:
        """Restart a backend that died, and adopt the ones that are alive."""
        for inst in list(self.instances.values()):
            if inst.backend is None or inst.backend.alive():
                continue
            log(f"  {inst.uid}: foxyvpn exited, restarting")
            async with self.swap_lock(inst.uid):
                if self.instances.get(inst.uid) is not inst:
                    continue        # deleted while this loop waited
                if inst.backend is not None and inst.backend.alive():
                    continue        # an exit recovery already replaced it
                internal = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
                await self._swap_backend_locked(inst, inst.tokens, internal, why="supervise")

    def schedule_recovery(self, inst: Instance) -> None:
        """Queue one recovery per instance after an unexpected backend exit."""
        state = self._recovery.setdefault(
            inst.uid, {"attempts": 0, "next_at": 0.0, "task": None})
        task = state.get("task")
        if task is not None and not task.done():
            return
        if self.instances.get(inst.uid) is not inst:
            return
        stable = state.pop("stable_task", None)
        if stable is not None:
            stable.cancel()          # this exit invalidates the previous horizon
        state["task"] = asyncio.create_task(self._recover(inst, state))

    async def _recover(self, inst: Instance, state: dict) -> None:
        try:
            while True:
                delay = state["next_at"] - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                try:
                    ok, degraded = await self._recover_once(inst)
                except Exception as exc:  # noqa: BLE001
                    log(f"  {inst.uid}: recovery attempt failed: {exc!r}")
                    ok, degraded = False, False
                state["attempts"] += 1
                delay = RECOVERY_BACKOFF[min(state["attempts"], len(RECOVERY_BACKOFF)) - 1]
                state["next_at"] = time.monotonic() + delay
                EVENTS.emit("recovery", uid=inst.uid, attempt=state["attempts"],
                            ok=ok, degraded=degraded, delay=delay)
                if ok:
                    self._reset_backoff_when_stable(inst, state)
                    return
                if self.instances.get(inst.uid) is not inst:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log(f"  {inst.uid}: recovery crashed: {exc!r}")
        finally:
            state["task"] = None

    def _reset_backoff_when_stable(self, inst: Instance, state: dict) -> None:
        """A replacement that survives one backoff horizon earns a fresh ladder."""
        backend = inst.backend

        async def check() -> None:
            await asyncio.sleep(RECOVERY_STABLE_SECONDS)
            if inst.backend is backend and backend is not None and backend.alive():
                state["attempts"] = 0
                state["next_at"] = 0.0
        state["stable_task"] = asyncio.create_task(check())

    async def _recover_once(self, inst: Instance) -> tuple[bool, bool]:
        async with self.swap_lock(inst.uid):
            if self.instances.get(inst.uid) is not inst:
                return True, False          # deleted since the exit
            if inst.backend is not None and inst.backend.alive():
                return True, False          # a rotate or restore already won
            tokens, fresh, degraded = await self.refresh_instance_tokens(inst)
            internal = self.store.next_port("internal_port", INTERNAL_PORT_BASE)
            try:
                replaced = await self._swap_backend_locked(inst, tokens, internal, why="recover")
            except BaseException:
                self._return_tokens(fresh)
                raise
            if replaced is None:
                self._return_tokens(fresh)
            return replaced is not None, degraded

    async def refresh_instance_tokens(self, inst: Instance) -> tuple[list[str], list[str], bool]:
        """Probe the instance's own tokens, then top the set up from free accounts.

        Returns (tokens, newly_allocated, degraded).  Probing is concurrent
        behind a small semaphore so five tokens fit the recovery budget; an
        unusable token is whatever the same probe rules mark dead, quarantined
        or no longer assigned to this instance."""
        snapshot = {a.token: a for a in self.store.accounts()}
        candidates = [t for t in inst.tokens if _serves(snapshot, t, inst.uid)]
        semaphore = asyncio.Semaphore(TOKENS_PER_INSTANCE)

        async def probe(token: str) -> None:
            async with semaphore:
                await self.probe_account(snapshot[token])

        try:
            await asyncio.wait_for(asyncio.gather(*(probe(t) for t in candidates)),
                                   timeout=RECOVERY_PROBE_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            log(f"  {inst.uid}: token refresh probe failed: {exc!r}")
            return list(inst.tokens), [], True
        after = {a.token: a for a in self.store.accounts()}
        survivors = [t for t in inst.tokens if _serves(after, t, inst.uid)]
        missing = TOKENS_PER_INSTANCE - len(survivors)
        fresh = self.allocate_tokens(inst.uid, missing) if missing > 0 else []
        degraded = missing > len(fresh)
        if not survivors and not fresh:
            return list(inst.tokens), [], True
        return survivors + fresh, fresh, degraded

    async def watch_backends(self) -> None:
        """Record each backend exit the second it happens and recover it.

        The exit record keeps the exact time and code; schedule_recovery
        replaces the backend without waiting for the next poll tick.
        supervise() stays as the safety net."""
        while True:
            await asyncio.sleep(EXIT_POLL_SECONDS)
            for inst in list(self.instances.values()):
                backend = inst.backend
                if backend is not None and backend.exited_at is None:
                    code = backend.proc.poll()
                    if code is not None:
                        backend.exited_at = time.time()
                        ran = backend.exited_at - backend.started_at
                        log(f"  {inst.uid}: foxyvpn exited (code={code}) after {ran:.0f}s")
                        EVENTS.emit("exit", uid=inst.uid, why=backend.why, pid=backend.proc.pid,
                                    code=code, ran_s=round(ran))
                        self.schedule_recovery(inst)
                if inst.front is not None:
                    inst.front.flush_stats()

    # -- startup ------------------------------------------------------------

    def kill_our_backends(self) -> None:
        """Kill foxyvpn processes we started earlier but no longer track.

        start() restores instances right after this, and each restore binds
        the row's internal port: a SIGTERM'd predecessor that has not exited
        yet still holds that port, and the replacement then dies at startup
        with EADDRINUSE.  So wait for the pids to go away (SIGKILL after a
        short grace) before returning."""
        marker = str(self.args.pool_dir)
        pids: list[int] = []
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/cmdline", "rb") as fh:
                    cmdline = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            if "foxyvpn" not in cmdline or marker not in cmdline:
                continue
            with contextlib.suppress(Exception):
                os.kill(int(name), signal.SIGTERM)
                pids.append(int(name))
        if not pids:
            return
        log(f"stopped {len(pids)} leftover foxyvpn process(es)")
        deadline = time.monotonic() + KILL_BACKENDS_GRACE
        while pids and time.monotonic() < deadline:
            pids = [pid for pid in pids if os.path.exists(f"/proc/{pid}")]
            if pids:
                time.sleep(0.1)
        for pid in pids:
            with contextlib.suppress(Exception):
                os.kill(pid, signal.SIGKILL)
        if pids:
            log(f"killed {len(pids)} leftover foxyvpn process(es) that ignored SIGTERM")

    async def restore_instance(self, inst: Instance) -> Instance | None:
        """Bring a store-backed instance up: front, token set, backend.

        Idempotent and also used mid-startup: a client can /register or
        /country an uid while probe_quota is still running, and must get
        that same instance (same public port) rather than a second one.
        Returns the tracked instance, or None when another coroutine is
        already binding its front."""
        if inst.uid in self.instances:
            return self.instances[inst.uid]
        if inst.uid in self._restoring:
            return None
        self._restoring.add(inst.uid)
        try:
            async with self.swap_lock(inst.uid):
                return await self._restore_locked(inst)
        finally:
            self._restoring.discard(inst.uid)

    async def _restore_locked(self, inst: Instance) -> Instance | None:
        tracked = self.instances.get(inst.uid)
        if tracked is not None:
            return tracked
        if self.store.instance(inst.uid) is None:
            return None                 # deleted while this restore waited
        accounts = {a.token: a for a in self.store.accounts()}
        # probe_quota above just marked revoked tokens dead; drop them
        # from the restored set and top up with verified-free accounts
        tokens = [t for t in inst.tokens if _serves(accounts, t, inst.uid)]
        missing = TOKENS_PER_INSTANCE - len(tokens)
        if missing > 0:
            tokens += self.allocate_tokens(inst.uid, missing)
        if not await self._bind_locked(inst, tokens, why="restore"):
            log(f"  {inst.uid}: foxyvpn did not come up")
        inst.tokens = tokens
        self.store.put_instance(inst)
        self.instances[inst.uid] = inst
        log(f"  {inst.uid}: restored on {self.args.bind_host}:{inst.public_port}")
        return inst

    async def start(self) -> None:
        self.refresh_accounts()
        await self.probe_quota()
        self.kill_our_backends()
        for inst in self.store.instances():
            # restore is idempotent: a client that already /registered or
            # /country'd this uid during the probe is tracked and skipped
            await self.restore_instance(inst)

    async def main_loop(self) -> None:
        while True:
            await asyncio.sleep(self.args.poll_interval)
            EVENTS.rotate_if_big()
            self.rotate_backend_logs()
            # Each stage is isolated: a crash in one must not skip the rest
            # (a skipped heal/rotate leaves dead instances stuck forever).
            for stage in (self.refresh_accounts, self.probe_quota,
                          self.supervise, self.heal_dead_assignments,
                          self.check_rotations):
                try:
                    r = stage()
                    if asyncio.iscoroutine(r):
                        await r
                except Exception as exc:  # noqa: BLE001
                    log(f"poll stage {stage.__name__} failed: {exc!r}")

    # -- HTTP ---------------------------------------------------------------

    async def handle(self, path: str, query: dict[str, list[str]]) -> tuple[int, str, str]:
        token = self.args.ui_token
        via_token = False
        if token:
            root = "/" + token
            if path.startswith(root + "/"):
                path = path[len(root):]
                via_token = True
        one = {k: v[0] for k, v in query.items() if v}
        if path == "/":
            # The UI lives only under the token; the bare root stays unused so
            # existing clients keep their paths.
            if not via_token:
                return 404, "text/plain", "not found\n"
            return 200, "text/html; charset=utf-8", UI_HTML
        if path == "/ui-state":
            return 200, "application/json", json.dumps(await self.ui_state(), indent=2)
        if path == "/register":
            uid = one.get("uid", "").strip()
            if not uid:
                return 400, "text/plain", "uid is required\n"
            inst = self.instances.get(uid)
            if inst is None:
                stored = self.store.instance(uid)
                if stored is not None:
                    # startup probe in progress: bring the stored instance up
                    # on its own port instead of creating a second one
                    inst = await self.restore_instance(stored) or stored
            if inst is None:
                inst = await self.create_instance(uid, one.get("country", ""),
                                                  one.get("proxy", ""))
            return 200, "application/json", json.dumps(self._instance_json(inst), indent=2)
        if path == "/delete":
            uid = one.get("uid", "").strip()
            if not uid:
                return 400, "text/plain", "uid is required\n"
            ok = await self.delete_instance(uid)
            return (200 if ok else 404), "application/json", json.dumps({"deleted": ok})
        if path == "/sub":
            uid = one.get("uid", "").strip()
            return 200, "text/yaml", self.subscription(uid or None)
        if path == "/list-servers":
            return 200, "application/json", json.dumps(self.server_list(), indent=2)
        if path == "/status":
            return 200, "application/json", json.dumps(self.status(), indent=2)
        if path == "/country":
            uid = one.get("uid", "").strip()
            if not uid:
                return 400, "text/plain", "uid is required\n"
            try:
                ok = await self.rotate_upstream(uid, one.get("country", ""),
                                                one.get("proxy", ""))
            except ValueError as exc:
                return 400, "text/plain", f"{exc}\n"
            if not ok:
                return 404, "text/plain", "no such client\n"
            inst = self.instances.get(uid) or self.store.instance(uid)
            if inst is None:
                return 404, "text/plain", "no such client\n"
            return 200, "application/json", json.dumps(self._instance_json(inst), indent=2)
        return 404, "text/plain", "not found\n"

    def _instance_json(self, inst: Instance) -> dict:
        return {
            "uid": inst.uid,
            "port": inst.public_port,
            "proxy": f"socks5://{self.args.bind_host}:{inst.public_port}",
            "country": inst.country,
            "upstream": inst.proxy,
            "accounts": len(inst.tokens),
            "created_at": inst.created_at,
            "rotated_at": inst.rotated_at,
            "backend_alive": bool(inst.backend and inst.backend.alive()),
        }

    def subscription(self, uid: str | None) -> str:
        instances = ([self.instances[uid]] if uid and uid in self.instances
                     else list(self.instances.values()) if not uid else [])
        lines = ["proxies:"]
        for inst in instances:
            name = f"foxyvpn-{inst.uid}"
            lines += [
                f'  - name: "{name}"',
                "    type: socks5",
                f"    server: {self.args.bind_host}",
                f"    port: {inst.public_port}",
                "    udp: false",
            ]
        lines += ["proxy-groups:"]
        lines += ["  - name: foxyvpn", "    type: select", "    proxies:"]
        for inst in instances:
            lines.append(f'      - "foxyvpn-{inst.uid}"')
        lines += ["rules:", "  - MATCH,foxyvpn"]
        return "\n".join(lines) + "\n"

    def server_list(self, max_age: float = 600.0) -> dict:
        """Country → upstream map.  Cached: the UI asks on every refresh."""
        from foxyvpn import serverlist

        now = time.time()
        if self._servers and now - self._servers[0] < max_age:
            return self._servers[1]
        try:
            countries = serverlist.fetch_server_list()
        except Exception:
            if self._servers:
                return self._servers[1]
            raise
        out: dict[str, Any] = {}
        for country in countries:
            servers = []
            for city in country.cities:
                for server in city.servers:
                    servers.append({"host": server.hostname, "port": server.port,
                                    "city": city.code,
                                    "quarantined": server.quarantined})
            out[country.code] = {"name": country.name, "servers": servers}
        self._servers = (now, out)
        return out

    def status(self) -> dict:
        accounts = self.store.accounts()
        return {
            "instances": [self._instance_json(i) for i in self.instances.values()],
            "accounts": {
                "total": len(accounts),
                "free": sum(1 for a in accounts if a.state == "free"),
                "assigned": sum(1 for a in accounts if a.state == "assigned"),
                "dead": sum(1 for a in accounts if a.state == "dead"),
                "quarantined": sum(1 for a in accounts if a.state == "quarantined"),
                "quota_left_bytes": sum(a.quota_left for a in accounts),
            },
        }

    async def ui_state(self) -> dict:
        """Everything the web UI renders, in one round trip."""
        try:
            countries = await asyncio.to_thread(self.server_list)
        except Exception as exc:  # noqa: BLE001
            # Remote Settings down: the page still works, the country picker
            # just falls back to "auto".
            log(f"server list unavailable for the ui: {exc}")
            countries = {}
        insts = []
        for inst in self.instances.values():
            item = self._instance_json(inst)
            item["relays"] = inst.front.total_relays() if inst.front is not None else 0
            status = self._status_file(inst)
            item["accepting"] = status.get("accepting")
            item["reason"] = status.get("reason")
            item["seconds_until_expiry"] = status.get("seconds_until_expiry")
            insts.append(item)
        accounts = self.store.accounts()
        return {
            "host": self.args.bind_host,
            "instances": insts,
            "countries": {code: info["name"] for code, info in countries.items()},
            "accounts": {
                "free": sum(1 for a in accounts if a.state == "free"),
                "assigned": sum(1 for a in accounts if a.state == "assigned"),
                "dead": sum(1 for a in accounts if a.state == "dead"),
                "quarantined": sum(1 for a in accounts if a.state == "quarantined"),
            },
        }

    def _status_file(self, inst: Instance) -> dict:
        path = os.path.join(self.args.pool_dir, safe_name(inst.uid) + ".status.json")
        try:
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}


# ── HTTP plumbing ───────────────────────────────────────────────────────────

class Handler(BaseHTTPRequestHandler):
    wrapper: Wrapper = None            # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        log("http " + (fmt % args))

    def _respond(self, code: int, ctype: str, body: str,
                 headers: dict[str, str] | None = None) -> None:
        payload = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _dispatch(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        token = self.wrapper.args.ui_token
        if token and parsed.path == "/" + token:
            # A trailing slash keeps the page's relative URLs inside the token.
            self._respond(302, "text/plain", "", {"Location": "/" + token + "/"})
            return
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


def detect_bind_host() -> str | None:
    """Find this host's Tailscale address.

    Binding the wrong address is worse than not binding at all -- a relay
    on 127.0.0.1 is unreachable from the tailnet -- so the lookup tries
    several ways and the caller refuses to start if none of them works.
    """
    for binary in ("tailscale", "/usr/bin/tailscale", "/usr/local/bin/tailscale"):
        try:
            out = subprocess.run([binary, "ip", "-4"], capture_output=True,
                                 text=True, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        if out:
            return out.splitlines()[0].strip()

    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                             text=True, timeout=10).stdout
        for line in out.splitlines():
            if "tailscale" not in line:
                continue
            parts = line.split()
            if len(parts) >= 4 and parts[2] == "inet":
                return parts[3].split("/")[0]
    except (OSError, subprocess.SubprocessError):
        pass

    # Tailscale hands out addresses in 100.64.0.0/10.
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            octets = info[4][0].split(".")
            if len(octets) == 4 and octets[0] == "100" and 64 <= int(octets[1]) <= 127:
                return info[4][0]
    except OSError:
        pass
    return None


def api_bind_host(args: argparse.Namespace) -> str:
    """The API socket's address; the relays and their URLs keep --bind-host."""
    return args.api_bind_host or args.bind_host


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="foxyvpn pool wrapper")
    ap.add_argument("--pool", default=DEFAULT_POOL)
    ap.add_argument("--auth-dir", default=DEFAULT_AUTH_DIR)
    ap.add_argument("--pool-dir", default=DEFAULT_POOL_DIR)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--foxyvpn", default=FOXYVPN_BIN)
    ap.add_argument("--guardian", default="https://vpn.mozilla.org")
    ap.add_argument("--bind-host", default=None,
                    help="address the API and the relays listen on "
                         "(default: this host's Tailscale address)")
    ap.add_argument("--bind-wait", type=float, default=90.0,
                    help="seconds to wait for the Tailscale address to appear")
    ap.add_argument("--api-bind-host", default=None,
                    help="address the API listens on (default: --bind-host; "
                         "the relays and advertised URLs keep --bind-host)")
    ap.add_argument("--api-port", type=int, default=8080)
    ap.add_argument("--poll-interval", type=float, default=600.0,
                    help="seconds between quota polls")
    ap.add_argument("--ui-token", default="",
                    help="serve the web UI and the whole API under /<token>/; "
                         "the token is the only credential (empty: UI disabled)")
    args = ap.parse_args(argv)
    if args.ui_token and (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.ui_token)
                          or args.ui_token in RESERVED_PATHS):
        print("--ui-token must be 1-64 chars of [A-Za-z0-9_-] and not an API path name",
              file=sys.stderr)
        return 2
    if args.bind_host is None:
        # After a boot the wrapper can start before tailscaled has come up.
        # Waiting a little is better than binding the wrong address, and
        # failing loudly is better still: a relay on 127.0.0.1 cannot be
        # reached from the tailnet, so it looks alive but serves nobody.
        deadline = time.time() + args.bind_wait
        while True:
            args.bind_host = detect_bind_host()
            if args.bind_host:
                break
            if time.time() >= deadline:
                print("could not determine the Tailscale address; "
                      "pass --bind-host explicitly", file=sys.stderr)
                return 2
            log("waiting for the Tailscale address...")
            time.sleep(5)

    os.makedirs(args.pool_dir, exist_ok=True)
    os.chmod(args.pool_dir, 0o700)
    global EVENTS
    EVENTS = EventLog(os.path.join(args.pool_dir, "events.jsonl"))
    for path in (args.db,):
        if os.path.exists(path):
            os.chmod(path, 0o600)

    wrapper = Wrapper(args)
    loop = asyncio.new_event_loop()
    wrapper.loop = loop
    asyncio.set_event_loop(loop)

    Handler.wrapper = wrapper
    http_host = api_bind_host(args)
    server = ThreadingHTTPServer((http_host, args.api_port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"api on http://{http_host}:{args.api_port}")
    if args.ui_token:
        log(f"web ui on http://{http_host}:{args.api_port}/{args.ui_token}/")
    else:
        log("web ui disabled (no --ui-token)")

    async def run() -> None:
        watch = loop.create_task(wrapper.watch_backends())
        try:
            await wrapper.start()
            await wrapper.main_loop()
        finally:
            watch.cancel()

    try:
        loop.run_until_complete(run())
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        loop.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
