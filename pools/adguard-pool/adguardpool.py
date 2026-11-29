#!/usr/bin/env python3
"""adguard-pool — 一個客戶端一個穩定 port，背後是 AdGuard 帳號的代理憑證。

AdGuard 的出口不是隧道：節點要 TLS(SNI) 進站，再送一個帶
Proxy-Authorization 的 CONNECT。所以這裡沒有 OpenVPN、沒有內層 socks：
front 終結 SOCKS5 / HTTP CONNECT，直接對節點開一條連線、搬位元組、順便計量。

額度是帳號級的（免費帳號 4 GiB/月）。一個 port 綁一顆帳號，本地記流量，
到 QUOTA_SOFT 就換下一顆，對外 port 不變。帳號來源是 adguard_register 的
accounts.jsonl（只讀，不寫回）。節點來自帳本裡的 node 欄位，外加選用的
node table（address|sni）。

API（無認證，信任網段）：
  GET /                        → dashboard
  GET /register?uid=N          → 配一個 port + 一顆帳號
  GET /rotate?uid=N            → 換一顆 node（port 與帳號不變）
  GET /delete?uid=N            → 釋放 port 與帳號
  GET /status                  → 每客戶端狀態 + 帳號池
  GET /accounts                → 帳號池
  GET /nodes                   → 節點清單
  GET /sub[?uid=N]             → mihomo 訂閱
"""
import base64
import json
import os
import random
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("AG_STATE", os.path.join(BASE, "state.json"))
LEDGER = os.environ.get("AG_LEDGER", "/var/lib/adguard/accounts.jsonl")
NODE_TABLE = os.environ.get("AG_NODES", "")
API_PORT = int(os.environ.get("AG_API_PORT", "8098"))
FRONT_BASE = int(os.environ.get("AG_FRONT_BASE", "22000"))
BIND_HOST = os.environ.get("AG_BIND_HOST", "127.0.0.1")
PUBLIC_HOST = os.environ.get("AG_PUBLIC_HOST", "")
QUOTA_SOFT = float(os.environ.get("AG_QUOTA_SOFT", "0.92"))
POLL = int(os.environ.get("AG_POLL", "120"))
IDLE = float(os.environ.get("AG_IDLE", "120"))
NODE_TIMEOUT = float(os.environ.get("AG_NODE_TIMEOUT", "15"))
BYTES_PER_GB = 1024 ** 3

TLS = ssl.create_default_context()
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE  # 節點憑證不是簽給 SNI 的 front domain

UI_HTML = """<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AdGuard pool</title>
<style>
:root{--bg:#0f1115;--fg:#e8eaf0;--muted:#8b93a7;--line:#232838;--card:#161a24;
      --ok:#3ecf8e;--warn:#e8b64c;--err:#e5544b;--accent:#4da3ff}
@media (prefers-color-scheme:light){
  :root{--bg:#f5f6fa;--fg:#161a22;--muted:#5d6577;--line:#e1e4ec;--card:#fff;--accent:#1f6feb}}
*{box-sizing:border-box}
body{margin:0;padding:24px;background:var(--bg);color:var(--fg);
     font:14px/1.55 system-ui,-apple-system,"Segoe UI","Noto Sans TC",sans-serif}
h1{margin:0 0 4px;font-size:18px}
.sub{color:var(--muted);font-size:12px;margin-bottom:18px}
#chips{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:18px}
.chip{border:1px solid var(--line);border-radius:8px;padding:5px 11px;font-size:12px;
      background:var(--card);color:var(--muted)}
.chip b{color:var(--fg)}
#list{display:grid;gap:12px;grid-template-columns:repeat(auto-fill,minmax(300px,1fr))}
.card{border:1px solid var(--line);border-radius:11px;background:var(--card);padding:14px}
.card h2{margin:0 0 10px;font-size:15px;display:flex;align-items:center;gap:8px}
.row{display:flex;justify-content:space-between;gap:10px;font-size:13px;color:var(--muted);
     padding:2px 0}
.row span:last-child{color:var(--fg);text-align:right;word-break:break-all}
.dot{width:8px;height:8px;border-radius:50%;background:var(--muted);flex:0 0 8px}
.ok .dot{background:var(--ok)}.warn .dot{background:var(--warn)}.err .dot{background:var(--err)}
.ok .state{color:var(--ok)}.warn .state{color:var(--warn)}.err .state{color:var(--err)}
.empty{border:1px dashed var(--line);border-radius:11px;padding:26px;text-align:center;
       color:var(--muted)}
button{font:inherit;border:1px solid var(--line);border-radius:8px;background:transparent;
       color:var(--fg);padding:6px 14px;cursor:pointer}
button:hover{border-color:var(--accent);color:var(--accent)}
footer{margin-top:22px;color:var(--muted);font-size:11px}
</style>
</head>
<body>
<h1>AdGuard 出口池</h1>
<div class="sub">一個 port 一顆帳號 · 額度到 92% 自動換號 · port 不變</div>
<div id="chips"></div>
<div id="list"></div>
<footer id="foot"></footer>
<script>
const BASE = location.pathname;
const list = document.getElementById("list");
const chips = document.getElementById("chips");

function chip(label, value) {
  const el = document.createElement("div");
  el.className = "chip";
  el.textContent = label + " ";
  const b = document.createElement("b");
  b.textContent = value;
  el.appendChild(b);
  return el;
}

function row(label, value) {
  const el = document.createElement("div");
  el.className = "row";
  const a = document.createElement("span");
  a.textContent = label;
  const b = document.createElement("span");
  b.textContent = value;
  el.append(a, b);
  return el;
}

async function rotate(uid) {
  const r = await fetch(BASE + "rotate?uid=" + encodeURIComponent(uid));
  if (r.ok) render();
}

function card(uid, c) {
  const el = document.createElement("div");
  el.className = "card " + c.state;
  const h = document.createElement("h2");
  const dot = document.createElement("i");
  dot.className = "dot";
  const name = document.createElement("span");
  name.textContent = uid;
  const state = document.createElement("span");
  state.className = "state";
  state.style.marginLeft = "auto";
  state.textContent = c.state_label;
  h.append(dot, name, state);
  el.appendChild(h);
  el.appendChild(row("port", c.port));
  el.appendChild(row("帳號", c.account || "—"));
  el.appendChild(row("額度已用 / 上限", c.used_gb + " / " + c.cap_gb + " GB"));
  el.appendChild(row("剩餘", c.left_gb + " GB"));
  el.appendChild(row("節點", c.node || "—"));
  if (c.previous) el.appendChild(row("上一個帳號", c.previous));
  const btn = document.createElement("button");
  btn.textContent = "換節點";
  btn.addEventListener("click", () => rotate(uid));
  el.appendChild(btn);
  return el;
}

async function render() {
  let data;
  try {
    const r = await fetch(BASE + "status", {cache: "no-store"});
    data = await r.json();
  } catch (e) {
    list.textContent = "";
    const box = document.createElement("div");
    box.className = "empty";
    box.textContent = "池沒有回應。";
    list.appendChild(box);
    return;
  }
  chips.textContent = "";
  chips.append(
    chip("帳號", data.accounts.total),
    chip("已分配", data.accounts.bound),
    chip("空閒", data.accounts.free),
    chip("額度用盡", data.accounts.exhausted),
    chip("失效", data.accounts.dead),
    chip("節點", data.nodes.length));
  list.textContent = "";
  const uids = Object.keys(data.clients || {});
  if (!uids.length) {
    const box = document.createElement("div");
    box.className = "empty";
    box.textContent = "尚無節點：先 GET /register?uid=<名字>。";
    list.appendChild(box);
  } else {
    uids.sort().forEach(uid => list.appendChild(card(uid, data.clients[uid])));
  }
  document.getElementById("foot").textContent =
    "更新 " + new Date().toLocaleTimeString() + " · " + data.ledger;
}

render();
setInterval(render, 5000);
</script>
</body>
</html>
"""


def log(msg):
    print(f"[pool] {msg}", flush=True)


def month_key(when=None):
    return time.strftime("%Y-%m", time.localtime(when or time.time()))


def mask_email(email):
    """Dashboard view: keep the domain, hide the local part."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return email[:2] + "***" if email else ""
    return (local[:2] or "**") + "***@" + domain


def gb(nbytes):
    return round(nbytes / BYTES_PER_GB, 2)


class AccountDead(Exception):
    """節點回了 407：憑證被拒絕，這是帳號的事實。"""


class NodeFailure(Exception):
    """節點連不上或不是 200：換一顆節點再說。"""


def parse_row(row, seen=None):
    """ledger 一行 -> Account；不合格回 (None, 原因)。"""
    if not isinstance(row, dict):
        return None, "not an object"
    user = str(row.get("proxy_user") or "").strip()
    secret = str(row.get("proxy_pass") or "").strip()
    email = str(row.get("email") or "").strip()
    node = row.get("node") or {}
    if not email:
        return None, "missing email"
    if not user or not secret:
        return None, "missing proxy credentials"
    if not node.get("address") or not node.get("sni"):
        return None, "missing node"
    try:
        cap_gb = float(row.get("quota_gb"))
    except (TypeError, ValueError):
        return None, "missing quota"
    if cap_gb <= 0:
        return None, "no quota left"
    if seen is not None and email in seen:
        return None, "duplicate email"
    return {"email": email, "user": user, "secret": secret,
            "address": str(node["address"]), "sni": str(node["sni"]),
            "cap": int(cap_gb * BYTES_PER_GB)}, None


def parse_ledger(text, seen=None):
    """回 (rows, skipped)；壞行跳過並記下來，不讓整個檔案失效。"""
    rows, skipped = [], []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except ValueError:
            skipped.append({"line": number, "reason": "not json"})
            continue
        row, why = parse_row(raw, seen)
        if row is None:
            skipped.append({"line": number, "reason": why})
            continue
        rows.append(row)
        if seen is not None:
            seen.add(row["email"])
    return rows, skipped


def load_node_table(path):
    rows = []
    if not path or not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or "|" not in line:
                continue
            address, sni = line.split("|", 1)
            rows.append({"address": address.strip(), "sni": sni.strip()})
    return rows


def dial_node(account, node, target, timeout=NODE_TIMEOUT):
    """對節點開一條 CONNECT 隧道；407 是帳號的死訊，其餘錯誤是節點的問題。"""
    raw = socket.create_connection((node["address"], int(node.get("port") or 443)),
                                   timeout=timeout)
    try:
        sock = TLS.wrap_socket(raw, server_hostname=node["sni"])
    except (OSError, ssl.SSLError) as exc:
        raw.close()
        raise NodeFailure("tls: %s" % exc)
    cred = base64.b64encode(
        ("%s:%s" % (account["user"], account["secret"])).encode()).decode()
    try:
        sock.sendall(("CONNECT %s HTTP/1.1\r\nHost: %s\r\n"
                      "Proxy-Authorization: Basic %s\r\n\r\n"
                      % (target, target, cred)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                raise NodeFailure("closed during CONNECT")
            head += chunk
    except (OSError, ssl.SSLError) as exc:
        sock.close()
        raise NodeFailure("connect: %s" % exc)
    line = head.split(b"\r\n", 1)[0]
    if b" 200 " in line:
        return sock
    sock.close()
    status = line.decode("latin1", "replace")
    if " 407 " in status:
        raise AccountDead(status)
    raise NodeFailure(status)


class Relay:
    """一個客戶端 port：終結交握，記下當下的帳號與節點，然後搬位元組。"""

    def __init__(self, pool, uid, port):
        self.pool = pool
        self.uid = uid
        self.port = port
        self.stop = threading.Event()
        self.conns = {}
        self.lock = threading.Lock()
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind((pool.bind_host, port))
        self.srv.listen(128)
        self.srv.settimeout(1.0)
        self.port = self.srv.getsockname()[1]  # 0 表示由核心挑，回填實際 port

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        return self

    def close(self):
        self.stop.set()
        try:
            # shutdown 讓還卡在 accept() 的執行緒立刻回來；只 close 的話
            # fd 會被那個執行緒多握住一個 accept 週期，port 就還沒得重用
            self.srv.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.srv.close()
        except OSError:
            pass
        self.kill_idle(0, 0)
        with self.lock:
            for conn in list(self.conns):
                self._drop(conn)

    def _loop(self):
        while not self.stop.is_set():
            try:
                client, _ = self.srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,),
                             daemon=True).start()

    def _drop(self, conn_id):
        entry = self.conns.pop(conn_id, None)
        if not entry:
            return
        for sock in entry["socks"]:
            try:
                sock.close()
            except OSError:
                pass

    def kill_idle(self, grace_req, grace_resp):
        """換節點後斬掉閒置的 keep-alive，讓下一個請求真的走新節點。"""
        now = time.time()
        with self.lock:
            for conn_id, entry in list(self.conns.items()):
                if (now - entry["last_down"] > grace_resp
                        and now - entry["last_up"] > grace_req):
                    self._drop(conn_id)

    def _open_target(self, client):
        """回 (target, socks5)；socks5 決定回覆格式。"""
        first = client.recv(1)
        if not first:
            raise OSError("client closed")
        if first == b"\x05":
            count = client.recv(1)
            if not count:
                raise OSError("client closed")
            client.recv(ord(count))
            client.sendall(b"\x05\x00")
            req = client.recv(4)
            if len(req) < 4 or req[1] != 1:
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                raise OSError("only CONNECT")
            kind = req[3]
            if kind == 1:
                host = socket.inet_ntoa(client.recv(4))
            elif kind == 3:
                size = client.recv(1)
                host = client.recv(ord(size)).decode("latin1")
            else:
                host = socket.inet_ntop(socket.AF_INET6, client.recv(16))
            port = struct.unpack("!H", client.recv(2))[0]
            return "%s:%d" % (host, port), True
        head = first
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                raise OSError("client closed")
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode("latin1")
        method, target = line.split(" ")[0:2]
        if method.upper() != "CONNECT" or ":" not in target:
            raise OSError("only CONNECT")
        return target, False

    def _serve(self, client):
        conn_id = id(client)
        upstream = None
        try:
            client.settimeout(60)
            target, socks5 = self._open_target(client)
            client.settimeout(None)
            account, node = self.pool.current(self.uid)
            if account is None:
                raise OSError("no account")
            try:
                upstream = self.pool.dial(account, node, target)
            except AccountDead as exc:
                self.pool.mark_dead(account, str(exc))
                account, node = self.pool.swap(self.uid, "dead")
                if account is None:
                    raise OSError("no spare account")
                upstream = self.pool.dial(account, node, target)
            except NodeFailure as exc:
                self.pool.note_node_failure(account, node, str(exc))
                raise
            if socks5:
                client.sendall(b"\x05\x00\x00\x01" + socket.inet_aton("0.0.0.0")
                               + struct.pack("!H", 0))
            else:
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            with self.lock:
                self.conns[conn_id] = {"socks": (client, upstream),
                                       "email": account["email"],
                                       "last_up": time.time(),
                                       "last_down": time.time()}
            self._pipe(client, upstream, conn_id)
        except Exception:
            if client and upstream is None:
                try:
                    if client.fileno() >= 0:
                        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                except OSError:
                    pass
        finally:
            if upstream is not None:
                with self.lock:
                    self.conns.pop(conn_id, None)
                for sock in (upstream, client):
                    try:
                        sock.close()
                    except OSError:
                        pass
            else:
                try:
                    client.close()
                except OSError:
                    pass

    def _pipe(self, client, upstream, conn_id):
        socks = [client, upstream]
        while True:
            readable, _, broken = select.select(socks, [], socks, IDLE)
            if broken or not readable:
                return
            for sock in readable:
                other = upstream if sock is client else client
                try:
                    data = sock.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                try:
                    other.sendall(data)
                except OSError:
                    return
                entry = self.conns.get(conn_id)
                if entry is None:
                    return
                entry["last_up" if sock is client else "last_down"] = time.time()
                self.pool.add_bytes(entry["email"], len(data))


class Pool:
    def __init__(self, state_path=STATE_PATH, ledger=LEDGER, node_table=NODE_TABLE,
                 front_base=FRONT_BASE, bind_host=BIND_HOST, dial=None):
        self.state_path = state_path
        self.ledger = ledger
        self.node_table = node_table
        self.front_base = front_base
        self.bind_host = bind_host
        self.dial = dial or dial_node
        self.lock = threading.RLock()
        self.accounts = {}
        self.nodes = []
        self.clients = {}
        self.relays = {}
        self.failures = {}
        self.next_port = front_base
        self.month = month_key()
        self._signature = None
        self._skipped = []

    # -- 狀態 --------------------------------------------------------
    def load(self):
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = {}
        self.next_port = int(data.get("next_port") or self.front_base)
        self.month = str(data.get("month") or month_key())
        for email, row in (data.get("accounts") or {}).items():
            self.accounts[email] = {
                "email": email, "user": "", "secret": "", "address": "",
                "sni": "", "cap": int(row.get("cap") or 0),
                "used": int(row.get("used") or 0),
                "state": str(row.get("state") or "free"),
                "bound_uid": str(row.get("bound_uid") or ""),
            }
        for uid, row in (data.get("clients") or {}).items():
            self.clients[uid] = {
                "uid": uid, "port": int(row.get("port") or 0),
                "email": str(row.get("email") or ""),
                "node": row.get("node") or None,
                "previous": str(row.get("previous") or ""),
                "history": list(row.get("history") or []),
            }
        return self

    def save(self):
        with self.lock:
            data = {
                "next_port": self.next_port,
                "month": self.month,
                "accounts": {email: {"used": a["used"], "state": a["state"],
                                     "cap": a["cap"], "bound_uid": a["bound_uid"]}
                             for email, a in self.accounts.items()},
                "clients": {uid: {"port": c["port"], "email": c["email"],
                                  "node": c["node"], "previous": c["previous"],
                                  "history": c["history"]}
                            for uid, c in self.clients.items()},
            }
            directory = os.path.dirname(os.path.abspath(self.state_path))
            os.makedirs(directory, exist_ok=True)
            temporary = self.state_path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=1, sort_keys=True)
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.state_path)

    # -- 帳本 --------------------------------------------------------
    def refresh(self, force=False):
        """ledger 變了才重讀；讀壞了保留上一份，不讓半行資料清空池子。"""
        try:
            info = os.stat(self.ledger)
            signature = (info.st_mtime_ns, info.st_size)
        except OSError as exc:
            if force or self._signature is not None:
                log("ledger unreadable: %r" % (exc,))
            return False
        if not force and signature == self._signature:
            return False
        try:
            with open(self.ledger, encoding="utf-8") as handle:
                text = handle.read()
        except OSError as exc:
            log("ledger read failed: %r" % (exc,))
            return False
        rows, skipped = parse_ledger(text)
        with self.lock:
            fresh = {}
            for row in rows:
                email = row["email"]
                old = self.accounts.get(email) or {}
                bound = old.get("state") == "bound" and old.get("bound_uid")
                fresh[email] = dict(old, **row)
                fresh[email]["stale"] = False
                fresh[email].setdefault("used", 0)
                if not bound:
                    fresh[email]["state"] = old.get("state") or "free"
                    fresh[email]["bound_uid"] = ""
                if fresh[email]["used"] >= fresh[email]["cap"]:
                    fresh[email]["state"] = "exhausted"
            # 帳本換版時，正被綁著的帳號留著上一份，不然使用中的客戶端會斷
            for email, old in self.accounts.items():
                if email not in fresh and old.get("state") == "bound" and old.get("bound_uid"):
                    fresh[email] = dict(old, stale=True)
            self.accounts = fresh
            self._skipped = skipped
            self._signature = signature
            self.nodes = self._collect_nodes()
        if skipped:
            log("ledger: %d line(s) skipped, first=%s" % (len(skipped), skipped[0]))
        return True

    def _collect_nodes(self):
        seen, nodes = set(), []
        for account in self.accounts.values():
            key = (account["address"], account["sni"])
            if key in seen or not account["address"]:
                continue
            seen.add(key)
            nodes.append({"address": account["address"], "sni": account["sni"]})
        for row in load_node_table(self.node_table):
            key = (row["address"], row["sni"])
            if key in seen:
                continue
            seen.add(key)
            nodes.append(row)
        return nodes

    def roll_month(self):
        now = month_key()
        if now == self.month:
            return False
        with self.lock:
            self.month = now
            for account in self.accounts.values():
                account["used"] = 0
                if account["state"] == "exhausted":
                    account["state"] = "free"
                    account["bound_uid"] = ""
            self.save()
        log("month rolled to %s: allowances reset" % now)
        return True

    # -- 配額 --------------------------------------------------------
    @staticmethod
    def _left(account):
        return max(0, account["cap"] - account["used"])

    def _take_account(self):
        for account in self.accounts.values():
            if account["state"] == "free":
                return account
        return None

    def note_node_failure(self, account, node, detail):
        key = account["email"]
        with self.lock:
            self.failures[key] = self.failures.get(key, 0) + 1
            count = self.failures[key]
        log("node failure %s via %s: %s" % (key, node.get("address"), detail[:120]))
        if len(self.nodes) < 2 and count >= 2:
            self.mark_dead(account, "no other node to retry")

    def mark_dead(self, account, detail=""):
        with self.lock:
            row = self.accounts.get(account["email"])
            if row is None:
                return False
            row["state"] = "dead"
            row["bound_uid"] = ""
            self.save()
        log("account dead %s: %s" % (account["email"], detail[:120]))
        return True

    def add_bytes(self, email, count):
        with self.lock:
            account = self.accounts.get(email)
            if account is None:
                return
            account["used"] += count
            spent = account["used"] >= account["cap"] * QUOTA_SOFT
            uid = account.get("bound_uid")
            if spent and account["state"] == "bound" and uid:
                self.swap(uid, "quota")

    # -- 節點與客戶端 ------------------------------------------------
    def _pick_node(self, exclude=()):
        pool = [n for n in self.nodes if n["address"] not in exclude]
        if not pool:
            pool = list(self.nodes)
        return random.choice(pool) if pool else None

    def current(self, uid):
        with self.lock:
            client = self.clients.get(uid)
            if not client:
                return None, None
            account = self.accounts.get(client["email"])
            if account is None or not account["address"]:
                return None, client["node"]
            node = client["node"] or {"address": account["address"],
                                     "sni": account["sni"]}
            return account, node

    def swap(self, uid, reason):
        """換一顆空閒帳號；沒有就留著原本那顆，讓 port 繼續服務。"""
        with self.lock:
            client = self.clients.get(uid)
            if client is None:
                return None, None
            old = self.accounts.get(client["email"])
            fresh = self._take_account()
            if fresh is None:
                return old, client.get("node")
            if old is not None:
                if reason == "quota":
                    old["state"] = "exhausted"
                elif old["state"] == "bound":
                    old["state"] = "free"
                old["bound_uid"] = ""
                client["previous"] = old["email"]
            fresh["state"] = "bound"
            fresh["bound_uid"] = uid
            client["email"] = fresh["email"]
            node = client.get("node") or {"address": fresh["address"],
                                         "sni": fresh["sni"]}
            client["node"] = node
            self.save()
        log("swap %s (%s) -> %s" % (uid, reason, fresh["email"]))
        return fresh, node

    def register(self, uid):
        with self.lock:
            client = self.clients.get(uid)
            if client and uid in self.relays:
                return self._client_json(uid), 200
            account = self._take_account()
            if account is None:
                return {"ok": False, "error": "no unused account left",
                        "accounts": self._accounts_json()}, 503
            node = self._pick_node()
            if node is None:
                return {"ok": False, "error": "no node known; seed a node table"}, 503
            relay = Relay(self, uid, self.next_port).start()
            self.next_port = max(self.next_port, relay.port) + 1
            port = relay.port
            self.relays[uid] = relay
            account["state"] = "bound"
            account["bound_uid"] = uid
            self.clients[uid] = {"uid": uid, "port": port, "email": account["email"],
                                 "node": node, "previous": "", "history": []}
            self.save()
        log("register %s -> port %d account %s" % (uid, port, account["email"]))
        return self._client_json(uid), 200

    def rotate(self, uid):
        with self.lock:
            client = self.clients.get(uid)
            if client is None:
                return {"ok": False, "error": "unknown uid"}, 404
            if len(self.nodes) < 2:
                return {"ok": False,
                        "error": "node shortage: %d node(s) known, need 2"
                                 % len(self.nodes)}, 503
            used = [client["node"]["address"]] if client.get("node") else []
            used += client.get("history") or []
            node = self._pick_node(exclude=used) or self._pick_node()
            if node is None:
                return {"ok": False, "error": "no node known"}, 503
            if client.get("node"):
                client["history"] = ([client["node"]["address"]]
                                     + (client["history"] or []))[:8]
            client["node"] = node
            self.save()
            relay = self.relays.get(uid)
        if relay:
            relay.kill_idle(0, 1)
        return {"ok": True, "uid": uid, "node": node["address"],
                "port": client["port"]}, 200

    def delete(self, uid):
        with self.lock:
            client = self.clients.pop(uid, None)
            relay = self.relays.pop(uid, None)
            if client is None:
                return {"deleted": False}
            account = self.accounts.get(client["email"])
            if account is not None:
                if account["state"] == "bound":
                    account["state"] = "free"
                account["bound_uid"] = ""
            self.save()
        if relay:
            relay.close()
        log("delete %s (port %d)" % (uid, client["port"]))
        return {"deleted": True, "port": client["port"]}

    def restore(self):
        """把上次的配置接回來；帳號已不在帳本裡的就此放手。"""
        for uid, client in list(self.clients.items()):
            account = self.accounts.get(client["email"])
            if account is None or account.get("stale"):
                log("restore %s: account gone from ledger" % uid)
                self.clients.pop(uid, None)
                continue
            try:
                self.relays[uid] = Relay(self, uid, client["port"]).start()
            except OSError as exc:
                log("restore %s failed: %r" % (uid, exc))
        self.save()

    # -- 檢視 --------------------------------------------------------
    def _client_json(self, uid):
        client = self.clients[uid]
        account = self.accounts.get(client["email"]) or {}
        node = client.get("node") or {}
        used = account.get("used", 0)
        cap = account.get("cap", 0)
        state, label = self._state_of(uid, account)
        return {"uid": uid, "port": client["port"],
                "account": mask_email(client["email"]),
                "node": node.get("address", ""),
                "used_gb": gb(used), "cap_gb": gb(cap),
                "left_gb": gb(max(0, cap - used)),
                "state": state, "state_label": label,
                "previous": mask_email(client.get("previous", "")) or ""}

    def _state_of(self, uid, account):
        if not account:
            return "err", "帳號不在帳本"
        state = account.get("state")
        if uid not in self.relays:
            return "muted", "尚未服務"
        if state == "dead":
            return "err", "帳號失效"
        if state == "exhausted" and self._take_account() is None:
            return "err", "額度用盡且無備援"
        if account.get("used", 0) >= account.get("cap", 0) * QUOTA_SOFT:
            return "warn", "額度將盡"
        return "ok", "服務中"

    def _accounts_json(self):
        return [{"email": mask_email(a["email"]), "state": a["state"],
                 "cap_gb": gb(a["cap"]), "used_gb": gb(a["used"]),
                 "left_gb": gb(self._left(a)),
                 "bound_uid": a.get("bound_uid", "")}
                for a in self.accounts.values()]

    def status(self):
        with self.lock:
            counts = {"total": len(self.accounts), "free": 0, "bound": 0,
                      "exhausted": 0, "dead": 0}
            for account in self.accounts.values():
                counts[account["state"]] = counts.get(account["state"], 0) + 1
            return {"clients": {uid: self._client_json(uid) for uid in self.clients},
                    "accounts": counts,
                    "nodes": self.nodes,
                    "ledger": "%s (%d line(s) skipped)" % (self.ledger, len(self._skipped)),
                    "month": self.month,
                    "shortage": counts["free"] == 0}

    def subscription(self, only_uid=None):
        lines = ["proxies:"]
        picked = [u for u in self.clients if not only_uid or u == only_uid]
        for uid in picked:
            lines += ["  - name: ag-%s" % uid,
                      "    type: socks5",
                      "    server: %s" % (PUBLIC_HOST or self.bind_host),
                      "    port: %d" % self.clients[uid]["port"],
                      "    udp: false"]
        if not picked:
            lines.append("  []")
        names = ", ".join("ag-%s" % u for u in picked) or "DIRECT"
        lines += ["proxy-groups:",
                  "  - name: AG",
                  "    type: select",
                  "    proxies: [%s]" % names,
                  "rules:",
                  "  - MATCH,AG"]
        return "\n".join(lines) + "\n"

    def supervise(self, stop):
        while not stop.wait(POLL):
            try:
                self.refresh()
                self.roll_month()
                for uid in list(self.clients):
                    account, _ = self.current(uid)
                    if account is None:
                        continue
                    spent = account["used"] >= account["cap"] * QUOTA_SOFT
                    if account["state"] == "dead" or spent:
                        self.swap(uid, "dead" if account["state"] == "dead" else "quota")
            except Exception as exc:  # 監督迴圈不能因為一輪壞掉就停
                log("supervise: %r" % (exc,))


class Handler(BaseHTTPRequestHandler):
    pool = None  # main() 設定

    def _send(self, code, payload, ctype="application/json"):
        body = (payload if isinstance(payload, str)
                else json.dumps(payload, ensure_ascii=False, indent=1)).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        print("[http] " + fmt % args, flush=True)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        path = parsed.path
        pool = self.pool
        if path in ("/", "/index.html"):
            return self._send(200, UI_HTML, "text/html")
        if path == "/register":
            if not query.get("uid"):
                return self._send(400, {"ok": False, "error": "uid required"})
            body, code = pool.register(query["uid"])
            return self._send(code, body)
        if path == "/rotate":
            body, code = pool.rotate(query.get("uid", ""))
            return self._send(code, body)
        if path == "/delete":
            return self._send(200, pool.delete(query.get("uid", "")))
        if path == "/status":
            return self._send(200, pool.status())
        if path == "/accounts":
            return self._send(200, {"accounts": pool._accounts_json()})
        if path == "/nodes":
            nodes = pool.nodes
            cc = (query.get("country") or "").upper()
            return self._send(200, {"count": len(nodes), "nodes": nodes})
        if path == "/sub":
            return self._send(200, pool.subscription(query.get("uid")), "text/yaml")
        return self._send(404, {"error": "not found"})


def main():
    pool = Pool().load()
    Handler.pool = pool
    pool.refresh(force=True)
    if len(pool.nodes) < 2:
        log("only %d node(s) known: rotate and the two-node dead rule stay off"
            % len(pool.nodes))
    pool.roll_month()
    pool.restore()
    stop = threading.Event()
    threading.Thread(target=pool.supervise, args=(stop,), daemon=True).start()
    server = ThreadingHTTPServer((BIND_HOST, API_PORT), Handler)
    log("API on %s:%d front %d+ accounts=%d nodes=%d"
        % (BIND_HOST, API_PORT, FRONT_BASE, len(pool.accounts), len(pool.nodes)))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        stop.set()


if __name__ == "__main__":
    sys.exit(main())
