#!/usr/bin/env python3
"""shared-mihomo register API: uid -> port(7911-7950) + 隨機釘節點 + 節點操作.

  GET /register?uid=N     -> 配一個空閒 port,釘一顆隨機活節點
  GET /rotate?uid=N       -> 原 port 重擲一顆隨機節點
  GET /node?uid=N&name=X  -> 釘指定節點
  GET /nodes              -> provider 全部節點名
  GET /status             -> 現有 uid 對照表
  GET /delete?uid=N       -> 釋放 port
"""
import ipaddress, json, os, random, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.environ.get("SHARED_MIHOMO_REG_STATE", os.path.join(BASE, "register.json"))
COOLDOWN = os.environ.get("SHARED_MIHOMO_COOLDOWN_STATE",
                          os.path.join(os.path.dirname(STATE), "cooldown.json"))
ALIVE_NODES = os.environ.get("SHARED_MIHOMO_ALIVE_NODES",
                             "/var/lib/vpngate-hub/publish/alive-nodes.json")
API = os.environ.get("SHARED_MIHOMO_API", "http://127.0.0.1:7910")
# The host each answer's proxy URL names: SHARED_MIHOMO_ADVERTISE where clients
# dial another address than the controller's.
API_HOST = (os.environ.get("SHARED_MIHOMO_ADVERTISE")
            or API.split("//", 1)[-1].split(":")[0])
PORTS = list(range(int(os.environ.get("SHARED_MIHOMO_PORT_BASE", "7911")),
                   int(os.environ.get("SHARED_MIHOMO_PORT_END", "7951"))))
# rotate 後斬掉這個 port 上閒置的 keep-alive 連線,讓下一個請求必走新節點(新出口 IP)。
# KILL_RESP_GRACE 必須大於上游最大 token 間隔(實測 6s),否則活串流會被誤砍。
KILL_RESP_GRACE = float(os.environ.get("KILL_RESP_GRACE", 15))
KILL_REQ_GRACE = float(os.environ.get("KILL_REQ_GRACE", 30))
# 每條連線的下載量最後一次變化的時間(mihomo 只有總計數器,沒有方向/時間戳)
_IDLE = {}
LOCK = threading.Lock()
_log = lambda *a: print(time.strftime("[%H:%M:%S]"), *a, flush=True)

def _state():
    try:
        with open(STATE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}

def _save(d, path=STATE):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)

def _cooldown_load():
    try:
        with open(COOLDOWN, encoding="utf-8") as fh:
            d = json.load(fh)
        if not isinstance(d, dict):
            return {}
    except FileNotFoundError:
        return {}
    except Exception:
        _log("cooldown state unreadable, starting empty:", COOLDOWN)
        return {}
    # An earlier build kept {exit ip: until} per uid at this path: those exits stay cooled.
    for uid, value in d.items():
        if isinstance(value, dict):
            d[uid] = [{"target": ip, "ip": ip, "prefix": None, "until": until} for ip, until in value.items()]
    return d

def _cooldown_prune(d):
    now = time.time()
    for uid in list(d):
        live = [e for e in d[uid] if e.get("until", 0) > now]
        if live:
            d[uid] = live
        else:
            del d[uid]

def _exit_ip(name):
    ip = (name or "").rsplit("-", 1)[-1]
    parts = ip.split(".")
    if len(parts) == 4 and all(x.isdigit() and int(x) <= 255 for x in parts):
        return ip
    return None

def _alive_ips():
    try:
        with open(ALIVE_NODES, encoding="utf-8") as fh:
            ips = {n.get("ip") for n in json.load(fh).get("nodes") or [] if n.get("ip")}
        return ips or None
    except FileNotFoundError:
        _log("alive file missing, using every alive node:", ALIVE_NODES)
        return None
    except Exception as e:
        _log("alive file unreadable, using every alive node:", ALIVE_NODES, repr(e))
        return None

def _cooldown_filter(uid, names):
    d = _cooldown_load()
    _cooldown_prune(d)
    entries = d.get(uid) or []
    if not entries:
        return names
    targets = {e["target"] for e in entries}
    target_ips = set()
    blocks = []
    for e in entries:
        if e.get("ip") and e.get("prefix"):
            try:
                blocks.append(ipaddress.ip_network("%s/%d" % (e["ip"], e["prefix"]), strict=False))
            except ValueError:
                pass
        try:
            target_ips.add(str(ipaddress.ip_address(e["target"])))
        except ValueError:
            pass
    out = []
    for n in names:
        if n in targets:
            continue
        ip = _exit_ip(n)
        if ip and ip in target_ips:
            continue
        if ip and any(ipaddress.ip_address(ip) in b for b in blocks):
            continue
        out.append(n)
    return out

def _ctrl(path, payload=None, method=None):
    data = json.dumps(payload).encode() if payload is not None else b""
    req = urllib.request.Request(API + path, data=data or b"",
                                 method=method or ("PUT" if payload is not None else "GET"),
                                 headers={"Content-Type": "application/json"} if payload else {})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read()
    return json.loads(body) if body else {}

def _nodes():
    d = _ctrl("/providers/proxies/hub")
    return d.get("proxies", [])  # single-provider path returns the provider object itself

def _node_names():
    return [p["name"] for p in _nodes()]

def _pin(port, uid=None, name=None, alive_only=True, scope=None):
    nodes = _nodes()
    names = [p["name"] for p in nodes]
    if alive_only:
        al = [p["name"] for p in nodes if p.get("alive", False)] or names
    else:
        al = names
    if not al:
        raise RuntimeError("no provider nodes")
    if name and name not in names:
        raise KeyError("node not exist: %s" % name)
    warning = None
    pick = name
    if pick is None:
        if scope != "global":
            alive_ips = _alive_ips()
            if alive_ips is not None:
                narrowed = [n for n in al if _exit_ip(n) in alive_ips]
                if narrowed:
                    al = narrowed
                else:
                    _log("alive file leaves no candidate, using every alive node")
        if uid:
            allowed = _cooldown_filter(uid, al)
            if not allowed:
                allowed = al
                warning = "cooldown_ignored"
            al = allowed
        pick = random.choice(al)
    _ctrl("/proxies/p%d" % port, {"name": pick})
    return pick, warning

def _idle_tracker():
    """背景輪詢:記住每條連線的下載量最後一次變化的時間。

    沒有這個 tracker 就分不出「活串流(token 之間 download 沒變)」與
    「閒置池(下載早就停了)」——mihomo 不給 per-connection 的流量時間。
    """
    while True:
        try:
            now = time.time()
            live = {}
            for c in _ctrl("/connections").get("connections") or []:
                live[c.get("id")] = (c.get("upload", 0), c.get("download", 0))
            with LOCK:
                for cid, (up, down) in live.items():
                    tr = _IDLE.get(cid)
                    if tr is None or tr["down"] != down:
                        _IDLE[cid] = {"last_down": now, "down": down}
                for cid in list(_IDLE):
                    if cid not in live:
                        _IDLE.pop(cid, None)
        except Exception as e:
            msg = repr(e)
            if msg != _idle_tracker.last_error:
                _log("idle tracker controller error:", msg)
                _idle_tracker.last_error = msg
        time.sleep(1.0)


_idle_tracker.last_error = None


def _kill_idle_conns(port):
    """關掉這個 listener 上閒置過久的連線(rotate 後讓下一個請求走新節點)。

    mihomo 只給 upload/download 總計數器,沒有方向也沒有「最後流量時間」。
    所以背景 task _idle_tracker 每秒輪詢一次,記住每條連線的下載量最後一次
    變化的時間點:
      - download 持續增加 -> 上游還在說話(活串流)-> 永不斬
      - download 停止增加 >= KILL_RESP_GRACE -> 回應結束、閒置池 -> 斬
      - download == 0 且 upload > 0 -> 請求已送、等首 byte(慢 TTFB) -> 保護
    KILL_RESP_GRACE 必須大於上游的 token 間隔(實測最大 6s),否則活串流
    會在兩 token 之間被誤判為閒置。
    """
    now = time.time()
    killed = 0
    for c in _ctrl("/connections").get("connections") or []:
        md = c.get("metadata") or {}
        if md.get("specialProxy") != "p%d" % port:
            continue
        cid = c.get("id")
        up, down = c.get("upload", 0), c.get("download", 0)
        tr = _IDLE.get(cid)
        if tr is None:
            continue                       # 剛建立,tracker 還沒看到
        if down == 0 and up > 0:
            continue                       # 等首 byte:保護
        if down == 0:
            continue                       # 還沒送出任何東西
        idle = now - tr["last_down"]
        if idle < KILL_RESP_GRACE:
            continue                       # 上游最近還在吐東西:活串流
        try:
            _ctrl("/connections/" + cid, method="DELETE")
            killed += 1
            _log("port %d: closed idle conn %s (download idle %.0fs)" % (port, cid, idle))
        except Exception as e:
            _log("port %d: close conn %s failed: %r" % (port, cid, e))
    return killed

class H(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass

    def do_GET(self):
        u = urlparse(self.path); q = {k: v[0] for k, v in parse_qs(u.query).items()}
        uid = q.get("uid", "").strip()
        try:
            if u.path == "/nodes":
                names = _node_names()
                return self._send(200, {"count": len(names), "nodes": names})
            with LOCK:
                st = _state()
                if u.path == "/status":
                    out = {k: {"port": v["port"], "node": v.get("node"), "added": v.get("added")} for k, v in st.items()}
                    return self._send(200, {"count": len(out), "clients": out})
                if not uid:
                    return self._send(400, {"error": "uid required"})
                if u.path == "/cooldown":
                    mode = q.get("mode", "")
                    if mode not in ("short", "long"):
                        return self._send(400, {"error": "mode must be short or long"})
                    cidr = q.get("cidr")
                    if cidr is not None:
                        try:
                            cidr = int(cidr)
                        except ValueError:
                            cidr = 0
                        if not 1 <= cidr <= 32:
                            return self._send(400, {"error": "cidr must be 1..32"})
                    target = q.get("target") or (st.get(uid) or {}).get("node")
                    if not target:
                        return self._send(404, {"error": "not registered", "uid": uid})
                    ip = _exit_ip(target)
                    until = time.time() + (3600 if mode == "short" else 86400)
                    d = _cooldown_load()
                    entries = [e for e in d.get(uid, []) if e.get("target") != target]
                    entries.append({"target": target, "ip": ip,
                                    "prefix": cidr if ip else None, "until": until})
                    d[uid] = entries
                    _cooldown_prune(d)
                    _save(d, COOLDOWN)
                    return self._send(200, {"uid": uid, "target": target, "until": until,
                                            "cidr": cidr if ip else None})
                scope = q.get("scope") or None
                if scope not in (None, "global"):
                    return self._send(400, {"error": "scope must be global"})
                if u.path == "/register":
                    if uid in st:
                        return self._send(200, {"uid": uid, "port": st[uid]["port"], "note": "already registered",
                                                "proxy": "http://%s:%d" % (API_HOST, st[uid]["port"])})
                    used = {v["port"] for v in st.values()}
                    free = [p for p in PORTS if p not in used]
                    if not free:
                        return self._send(503, {"error": "all ports taken", "count": len(st)})
                    port = random.choice(free)
                    node, warn = _pin(port, uid, scope=scope)
                    st[uid] = {"port": port, "node": node, "added": time.time()}
                    _save(st)
                    _log("%s: -> port %d, node %s" % (uid, port, node))
                    body = {"uid": uid, "port": port, "node": node,
                            "proxy": "http://%s:%d" % (API_HOST, port),
                            "controller": API}
                    if warn:
                        body["warning"] = warn
                    return self._send(200, body)
                if uid not in st:
                    return self._send(404, {"error": "not registered", "uid": uid}) if u.path != "/delete" else self._send(200, {"deleted": False})
                if u.path == "/rotate":
                    prev = st[uid].get("node")
                    node, warn = _pin(st[uid]["port"], uid, scope=scope)
                    st[uid]["node"] = node; _save(st)
                    _log("%s: rotate -> %s" % (uid, node))
                    killed = _kill_idle_conns(st[uid]["port"])
                    body = {"uid": uid, "port": st[uid]["port"], "node": node,
                            "killed_idle_conns": killed}
                    warns = [w for w in (warn, "unchanged" if node == prev else None) if w]
                    if warns:
                        body["warning"] = ",".join(warns)
                    return self._send(200, body)
                if u.path == "/node":
                    st[uid]["node"], _ = _pin(st[uid]["port"], uid, q.get("name")); _save(st)
                    killed = _kill_idle_conns(st[uid]["port"])
                    return self._send(200, {"uid": uid, "port": st[uid]["port"], "node": st[uid]["node"],
                                            "killed_idle_conns": killed})
                if u.path == "/delete":
                    del st[uid]; _save(st)
                    _log("%s: deleted" % uid)
                    return self._send(200, {"deleted": True})
                return self._send(404, {"error": "no such path"})
        except (KeyError, RuntimeError) as e:
            return self._send(404, {"error": str(e)})
        except Exception as e:
            _log("ERROR", u.path, repr(e))
            return self._send(502, {"error": repr(e)})
    do_POST = do_GET

if __name__ == "__main__":
    host = os.environ.get("SHARED_MIHOMO_REG_BIND", "127.0.0.1")
    port = int(os.environ.get("SHARED_MIHOMO_REG_PORT", "8095"))
    threading.Thread(target=_idle_tracker, daemon=True).start()
    _log("shared-mihomo register api on %s:%d" % (host, port))
    ThreadingHTTPServer((host, port), H).serve_forever()
