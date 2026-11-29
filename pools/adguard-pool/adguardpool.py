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
import re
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
METER_FLUSH = int(os.environ.get("AG_METER_FLUSH", str(256 * 1024)))
UID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_HEAD = 32768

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


def parse_row(row):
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
    return {"email": email, "user": user, "secret": secret,
            "address": str(node["address"]), "sni": str(node["sni"]),
            "cap": int(cap_gb * BYTES_PER_GB)}, None


def parse_ledger(text):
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
        row, why = parse_row(raw)
        if row is None:
            skipped.append({"line": number, "reason": why})
            continue
        rows.append(row)
    return rows, skipped


def load_node_table(path):
    rows = []
    if not path:
        return rows
    try:
        handle = open(path, encoding="utf-8")
    except OSError:
        return rows
    with handle:
        for line in handle:
            line = line.strip()
            if not line or "|" not in line:
                continue
            address, sni = line.split("|", 1)
            rows.append({"address": address.strip(), "sni": sni.strip()})
    return rows


def recv_exact(sock, count):
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("closed mid-frame")
        data += chunk
    return data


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
        sock.settimeout(None)  # handshake 的期限不能跟著搬資料
        return sock
    sock.close()
    status = line.decode("latin1", "replace")
    if " 407 " in status:
        raise AccountDead(status)
    raise NodeFailure(status)


class Relay:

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
            except OSError as exc:
                if self.stop.is_set():
                    return
                log("accept %s: %r" % (self.uid, exc))  # EMFILE 之類不該讓 port 卡死
                time.sleep(0.5)
                continue
            threading.Thread(target=self._serve, args=(client,),
                             daemon=True).start()

    def _drop(self, conn_id):
        entry = self.conns.pop(conn_id, None)
        if not entry:
            return
        for sock in entry["socks"]:
            try:
                # shutdown 才會讓對面收到 EOF；只 close 有機會讓它掛著等下一個位元組
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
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
        first = client.recv(1)
        if not first:
            raise OSError("client closed")
        if first == b"\x05":
            count = recv_exact(client, 1)
            recv_exact(client, ord(count))
            client.sendall(b"\x05\x00")
            req = recv_exact(client, 4)
            if req[1] != 1:
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)
                raise OSError("only CONNECT")
            kind = req[3]
            if kind == 1:
                host = socket.inet_ntoa(recv_exact(client, 4))
            elif kind == 3:
                host = recv_exact(client, ord(recv_exact(client, 1))).decode("latin1")
            else:
                host = socket.inet_ntop(socket.AF_INET6, recv_exact(client, 16))
            port = struct.unpack("!H", recv_exact(client, 2))[0]
            if not host or any(ch in host for ch in "\r\n \t"):
                raise OSError("bad host")  # host 會進 CONNECT 行，不能帶控制字元
            return "%s:%d" % (host, port), True
        head = first
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                raise OSError("client closed")
            head += chunk
            if len(head) > MAX_HEAD:
                raise OSError("header too large")
        line = head.split(b"\r\n", 1)[0].decode("latin1")
        method, target = line.split(" ")[0:2]
        if method.upper() != "CONNECT" or ":" not in target:
            raise OSError("only CONNECT")
        return target, False

    def _serve(self, client):
        conn_id = id(client)
        upstream = None
        socks5 = False
        try:
            client.settimeout(60)
            target, socks5 = self._open_target(client)
            client.settimeout(None)
            account, node = self.pool.current(self.uid)
            if account is None:
                raise OSError("no account")
            for _ in range(3):
                try:
                    upstream = self.pool.dial(account, node, target)
                    self.pool.note_node_ok(account, node)
                    break
                except AccountDead as exc:
                    self.pool.mark_dead(account, str(exc))
                    account, node = self.pool.swap(self.uid, "dead")
                    if account is None:
                        raise OSError("no spare account")
                except NodeFailure as exc:
                    self.pool.note_node_failure(account, node, str(exc))
                    nxt = self.pool.next_node(exclude=[node.get("address")])
                    if nxt is None:
                        raise
                    node = nxt
                    self.pool.set_node(self.uid, node)
            if upstream is None:
                raise OSError("no usable account or node")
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
        except Exception as exc:
            if upstream is None:
                log("relay %s refused: %r" % (self.uid, exc))
            if client and upstream is None:
                try:
                    if client.fileno() >= 0:
                        # SOCKS client 收到的是 SOCKS 失敗碼，不是一段 HTTP
                        client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6 if socks5
                                       else b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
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
        pending = 0  # 每 chunk 都抓全域鎖會讓所有 relay 排隊，累積後整批記
        email = (self.conns.get(conn_id) or {}).get("email", "")
        try:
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
                    pending += len(data)
                    if pending >= METER_FLUSH:
                        self.pool.add_bytes(email, pending)
                        pending = 0
        finally:
            if pending and email:  # 收線前把不滿一批的尾數記掉
                self.pool.add_bytes(email, pending)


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
        self.failures = {}  # (email, node address) -> 連續失敗次數
        self.next_port = front_base
        self.month = month_key()
        self._signature = None
        self._skipped = []

    # -- 狀態 --------------------------------------------------------
    def load(self):
        os.makedirs(os.path.dirname(os.path.abspath(self.state_path)), exist_ok=True)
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
                # 還綁著活客戶端的帳號不能變 free，否則會被第二個客戶端配走
                if account["state"] == "exhausted" and not account["bound_uid"]:
                    account["state"] = "free"
            self.save()
        log("month rolled to %s: allowances reset" % now)
        return True

    # -- 配額 --------------------------------------------------------
    @staticmethod
    def _left(account):
        return max(0, account["cap"] - account["used"])

    def _free_account(self):
        for account in self.accounts.values():
            if account["state"] == "free":
                return account
        return None

    def note_node_ok(self, account, node):
        with self.lock:
            self.failures.pop((account["email"], node.get("address")), None)

    def note_node_failure(self, account, node, detail):
        """失敗只說明這顆節點有問題。同一帳號在兩顆不同節點都失敗才判它死；
        只有一顆節點時，連續兩次失敗就是沒有別的選擇，也判死。"""
        key = (account["email"], node.get("address"))
        with self.lock:
            self.failures[key] = self.failures.get(key, 0) + 1
            tried = {addr for (email, addr) in self.failures
                     if email == account["email"]}
            total = sum(count for (email, addr), count in self.failures.items()
                        if email == account["email"])
        log("node failure %s via %s: %s" % (mask_email(account["email"]),
                                            node.get("address"), detail[:120]))
        if len(tried) >= 2 or (len(self.nodes) < 2 and total >= 2):
            self.mark_dead(account, "no usable node left")

    def mark_dead(self, account, detail=""):
        with self.lock:
            row = self.accounts.get(account["email"])
            if row is None:
                return False
            row["state"] = "dead"
            row["bound_uid"] = ""
            self.save()
        log("account dead %s: %s" % (mask_email(account["email"]), detail[:120]))
        return True

    @staticmethod
    def _spent(account):
        return account["used"] >= account["cap"] * QUOTA_SOFT

    def add_bytes(self, email, count):
        uid = ""
        with self.lock:
            account = self.accounts.get(email)
            if account is None:
                return
            account["used"] += count
            if account["state"] == "bound":
                if account["used"] >= account["cap"]:
                    account["state"] = "exhausted"  # 用完就別再服務
                    account["bound_uid"] = ""
                elif self._spent(account):
                    uid = account.get("bound_uid") or ""
        # save() 會寫整個狀態檔，swap 也在裡面；放到鎖外用同樣的鎖排隊
        if uid:
            self.swap(uid, "quota")

    # -- 節點與客戶端 ------------------------------------------------
    def _pick_node(self, exclude=()):
        pool = [n for n in self.nodes if n["address"] not in exclude]
        return random.choice(pool) if pool else None

    def next_node(self, exclude=()):
        """一定有結果的挑法：只給 register 用，rotate 要的是「沒有就說沒有」。"""
        return self._pick_node(exclude) or (random.choice(self.nodes) if self.nodes else None)

    def set_node(self, uid, node):
        with self.lock:
            client = self.clients.get(uid)
            if client is not None:
                client["node"] = node
                self.save()

    def current(self, uid):
        with self.lock:
            client = self.clients.get(uid)
            if not client:
                return None, None
            account = self.accounts.get(client["email"])
            if account is None or not account["address"]:
                return None, client["node"]
            if account["state"] in ("exhausted", "dead") and not self._free_account():
                return None, client["node"]  # R9：額度沒了又沒備援，port 就回 502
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
            fresh = self._free_account()
            if fresh is None:
                return None, client.get("node")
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
        log("swap %s (%s) -> %s" % (uid, reason, mask_email(fresh["email"])))
        return fresh, node

    def register(self, uid):
        with self.lock:
            client = self.clients.get(uid)
            if client:
                if uid not in self.relays:  # restore 時 port 被占走過，重開
                    try:
                        self.relays[uid] = Relay(self, uid, client["port"]).start()
                    except OSError as exc:
                        log("register %s: cannot rebind port %d: %r"
                            % (uid, client["port"], exc))
                        return {"ok": False, "error": "port %d unavailable"
                                % client["port"]}, 503
                return self._client_json(uid), 200
            if len(self.nodes) < 2:
                return {"ok": False,
                        "error": "node shortage: %d node(s) known, need 2"
                                 % len(self.nodes)}, 503
            account = self._free_account()
            if account is None:
                return {"ok": False, "error": "no unused account left",
                        "accounts": self._accounts_json()}, 503
            node = self.next_node()
            if node is None:
                return {"ok": False, "error": "no node known; seed a node table"}, 503
            try:
                relay = Relay(self, uid, self.next_port).start()
            except OSError as exc:
                return {"ok": False, "error": "cannot bind port: %r" % (exc,)}, 503
            self.next_port = max(self.next_port, relay.port) + 1
            port = relay.port
            self.relays[uid] = relay
            account["state"] = "bound"
            account["bound_uid"] = uid
            self.clients[uid] = {"uid": uid, "port": port, "email": account["email"],
                                 "node": node, "previous": "", "history": []}
            self.save()
        log("register %s -> port %d account %s" % (uid, port, mask_email(account["email"])))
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
            node = self._pick_node(exclude=used)
            if node is None:
                return {"ok": False, "error": "node shortage: no unused node left"}, 503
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
                if account is not None:
                    account["state"] = "dead"  # 沒有憑證就永遠不該再被配出去
                    account["bound_uid"] = ""
                continue
            try:
                self.relays[uid] = Relay(self, uid, client["port"]).start()
            except OSError as exc:
                log("restore %s failed: %r" % (uid, exc))
        self.save()

    # -- 檢視 --------------------------------------------------------
    def _client_json(self, uid, free_available=None):
        client = self.clients[uid]
        account = self.accounts.get(client["email"]) or {}
        node = client.get("node") or {}
        used = account.get("used", 0)
        cap = account.get("cap", 0)
        state, label = self._state_of(uid, account, free_available)
        return {"uid": uid, "port": client["port"],
                "account": mask_email(client["email"]),
                "node": node.get("address", ""),
                "used_gb": gb(used), "cap_gb": gb(cap),
                "left_gb": gb(max(0, cap - used)),
                "state": state, "state_label": label,
                "previous": mask_email(client.get("previous", "")) or ""}

    def _state_of(self, uid, account, free_available=None):
        if free_available is None:
            free_available = self._free_account() is not None
        if not account:
            return "err", "帳號不在帳本"
        state = account.get("state")
        if uid not in self.relays:
            return "muted", "尚未服務"
        if state == "dead":
            return "err", "帳號失效"
        if state == "exhausted" and not free_available:
            return "err", "額度用盡且無備援"
        if self._spent(account):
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
            free_available = counts["free"] > 0
            return {"clients": {uid: self._client_json(uid, free_available)
                                for uid in self.clients},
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
                self.save()  # 計量是累積在記憶體裡的，每一輪落盤才撐得過重啟
            except Exception as exc:  # 監督迴圈不能因為一輪壞掉就停
                log("supervise: %r" % (exc,))


class Handler(BaseHTTPRequestHandler):
    pool = None  # main() 設定
    timeout = 15  # 沒送完的請求不能永遠佔一條執行緒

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
            if not UID_RE.match(query.get("uid") or ""):
                return self._send(400, {"ok": False,
                                        "error": "uid must match [A-Za-z0-9._-]{1,64}"})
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
            return self._send(200, {"count": len(pool.nodes), "nodes": pool.nodes})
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
        pass
    finally:
        stop.set()
        pool.save()  # 記憶體裡的計量只能在這裡補寫


if __name__ == "__main__":
    sys.exit(main())
