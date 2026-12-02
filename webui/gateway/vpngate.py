"""The VPNGate subscription document, built from the hub's publish files.

The selection contract is the Cloudflare Worker's: the same parameter names,
defaults, filters, sort keys and document shape, served off the files the
vpngate hub publishes on this host instead of Workers KV. Node records carry
`cc`, `ip`, `k` (t or u; g means a guest node and is dropped), `p`, `pi`,
`sc`, `sp`, and the quality fields `r`, `f`, `u`; any field may be absent, and
an absent one is unknown.

Errors are kinds, not exceptions: `publish_unavailable` when the node file or
the OpenVPN template is missing, unparsable or empty, `empty_filter` when the
filters leave no node.
"""
import json
import os
import re
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PUBLISH_UNAVAILABLE = "publish_unavailable"
EMPTY_FILTER = "empty_filter"
DOCUMENT = "document"

NAME_MAX = 40
N_DEFAULT, N_MAX = 8, 1000
SORTS = ("score", "clean", "ping", "speed")
_NAME_BREAKS = re.compile(r'[",\\\r\n]')


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def load_nodes(path):
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    return [n for n in (doc.get("nodes") or []) if isinstance(n, dict)]


def load_template(path):
    if not os.path.isabs(path):
        path = os.path.join(REPO_ROOT, path)
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _usable(node):
    if node.get("k") == "g":
        return False
    port = _int(node.get("p"), 0)
    return bool(node.get("ip")) and 0 < port <= 65535


def filter_nodes(nodes, params):
    ccs = {c.upper() for c in re.split(r"[,\s]+", params.get("cc") or "") if c}
    proto = params.get("proto") or "any"
    min_sp = _int(params.get("min"), 0)
    maxping = _int(params.get("maxping"), 0)
    clean = params.get("clean") == "1"
    maxrisk = None if params.get("maxrisk") in (None, "") else _int(params.get("maxrisk"), None)
    usable_only = params.get("usable") == "1"
    out = []
    for n in nodes:
        if not _usable(n):
            continue
        if ccs and str(n.get("cc") or "").upper() not in ccs:
            continue
        k = n.get("k")
        if proto == "tcp" and k != "t":
            continue
        if proto == "udp" and k != "u":
            continue
        sp = n.get("sp")
        if min_sp and sp is not None and sp < min_sp:
            continue
        pi = n.get("pi")
        if maxping and pi is not None and pi > maxping:
            continue
        risk = n.get("r")
        if maxrisk is not None and (risk is None or risk > maxrisk):
            continue
        if clean:
            flags = str(n.get("f") or "")
            if risk is None:
                continue
            if (len(flags) >= 1 and flags[0] == "1") or \
               (len(flags) >= 2 and flags[1] == "1") or 100 - int(risk) < 50:
                continue
        if usable_only and n.get("u") != 1:
            continue
        out.append(n)
    return out


def sort_nodes(nodes, sort):
    if sort not in SORTS:
        sort = "score"

    def score_dn(n):
        return -_int(n.get("sc"), 0)

    def risk_asc(n):
        r = n.get("r")
        return (1, 0) if r is None else (0, r)

    def ping_asc(n):
        p = n.get("pi")
        return (1, 0) if p is None else (0, p)

    def speed_dn(n):
        s = n.get("sp")
        return (1, 0) if s is None else (0, -s)

    key = {
        "score": lambda n: (score_dn(n), risk_asc(n), ping_asc(n), speed_dn(n)),
        "clean": lambda n: (risk_asc(n), score_dn(n), ping_asc(n), speed_dn(n)),
        "ping": lambda n: (ping_asc(n), risk_asc(n), score_dn(n)),
        "speed": lambda n: (speed_dn(n), score_dn(n), ping_asc(n), risk_asc(n)),
    }[sort]
    return sorted(nodes, key=key)


def select(nodes, params):
    nodes = filter_nodes(nodes, params)
    nodes = sort_nodes(nodes, params.get("sort") or "score")
    seen, out = set(), []
    for n in nodes:
        ip = n.get("ip")
        if ip in seen:
            continue
        seen.add(ip)
        out.append(n)
    n_max = max(1, min(N_MAX, _int(params.get("n"), N_DEFAULT)))
    return out[:n_max]


def _block(name, text):
    return ["    %s: |" % name] + ["      " + line for line in text.rstrip().splitlines()]


def _node_name(n):
    cc = re.sub(r"[^A-Z]", "", str(n.get("cc") or "UN").upper()) or "UN"
    return "VG-%s-%s" % (cc, n["ip"])


def _group_name(params):
    """The named select group: it is written as a quoted YAML scalar and as the
    target of a MATCH rule, so a quote, a backslash, a comma or a newline would
    break the document; such a name answers the default."""
    name = (params.get("name") or "")[:NAME_MAX]
    return name if name and not _NAME_BREAKS.search(name) else "VPNGate"


def render(nodes, ovpn, params, header):
    name = _group_name(params)
    names = [_node_name(n) for n in nodes]
    L = list(header)
    L += ['mixed-port: 7890', 'allow-lan: false', 'bind-address: "*"',
          'mode: rule', 'log-level: info', 'ipv6: false',
          'unified-delay: true', 'tcp-concurrent: true',
          'find-process-mode: off']
    L += ["proxies:"]
    for n, node_name in zip(nodes, names):
        L += ['  - name: "%s"' % node_name, '    type: openvpn',
              '    server: %s' % n["ip"], '    port: %d' % _int(n.get("p")),
              '    proto: %s' % ("tcp" if n.get("k") == "t" else "udp"),
              '    udp: true',
              '    cipher: %s' % ovpn["cipher"],
              '    auth: %s' % ovpn["auth"]]
        L += _block("ca", ovpn["ca"])
        L += _block("cert", ovpn["cert"])
        L += _block("key", ovpn["key"])
        L += ['    mtu: %s' % ovpn.get("mtu", 1100),
              '    ping: %s' % ovpn.get("ping", 10)]
    L += ["proxy-groups:"]
    L += ['  - name: "VPNGate-Auto"', '    type: url-test',
          '    url: "http://www.gstatic.com/generate_204"',
          '    interval: 300', '    tolerance: 120', '    proxies:']
    L += ['      - "%s"' % node_name for node_name in names]
    L += ['  - name: "%s"' % name, '    type: select', '    proxies:',
          '      - "VPNGate-Auto"']
    L += ['      - "%s"' % node_name for node_name in names]
    L += ['      - "DIRECT"']
    L += ["rules:",
          '  - "GEOIP,LAN,DIRECT,no-resolve"',
          '  - "GEOIP,CN,DIRECT"',
          '  - "MATCH,%s"' % name]
    return "\n".join(L) + "\n"


def build(cfg, params):
    path = cfg["vpngate_nodes"]
    try:
        nodes = load_nodes(path)
        published = os.path.getmtime(path)
    except (OSError, ValueError):
        return PUBLISH_UNAVAILABLE, ""
    if not nodes:
        return PUBLISH_UNAVAILABLE, ""
    picked = select(nodes, params)
    if not picked:
        return EMPTY_FILTER, ""
    try:
        ovpn = load_template(cfg["vpngate_ovpn_template"])
    except (OSError, ValueError):
        return PUBLISH_UNAVAILABLE, ""
    header = [
        "# VPNGate subscription from the ppc gateway (%s)" % cfg.get("public_host", ""),
        "# hub publish file written %s" % _iso(published),
    ]
    try:
        return DOCUMENT, render(picked, ovpn, params, header)
    except KeyError:
        return PUBLISH_UNAVAILABLE, ""
