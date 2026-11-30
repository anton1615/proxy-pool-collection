"""Build the subscription profile from the pools' current instances.

Each pool's inventory is read through the shell, one adapter per pool, and
turned into one VLESS-over-WebSocket node per instance, named and grouped as
the pool's own /sub names them. Every node path comes from node_path, which
the relay and the mihomo listener read too.

The log never carries the prefix.
"""
import json
import re
import urllib.request
from collections import namedtuple
from urllib.parse import urlsplit

from .log import log_note

LOOPBACK = "127.0.0.1"
SHELL_TIMEOUT = 5
PROXY_GROUP = "PROXY"
# A proxy URL that binds every address, or names no host, reaches the pool host.
WILDCARD_HOSTS = (None, "0.0.0.0")
_UID = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _listed(key, field):
    """Adapter for a body that lists entries, each with a uid and a proxy URL."""
    def adapt(body):
        return [(entry.get("uid"), entry.get(field)) for entry in body.get(key) or []]
    return adapt


def _clients(body):
    """Adapter for shared-mihomo: clients keyed by uid, each an HTTP port on loopback."""
    return [(uid, "http://%s:%s" % (LOOPBACK, rec.get("port")))
            for uid, rec in (body.get("clients") or {}).items()]


Pool = namedtuple("Pool", "status adapt group prefix")

# One record per pool: the status path on the shell, the adapter reading its
# body, and the group and node name prefix the pool's own /sub uses.
POOLS = {
    "foxy": Pool("/p/foxy/status", _listed("instances", "proxy"), "foxyvpn", "foxyvpn-"),
    "urn": Pool("/p/urn/status", _listed("instances", "proxy"), "urn", "urn-"),
    "ws": Pool("/p/ws/status", _listed("nodes", "socks"), "WS", "ws-"),
    "vg": Pool("/p/vg/api/status", _clients, "vg", "vg-"),
}


def _valid_uid(uid):
    """A uid that is safe as a path segment and as part of a node name."""
    return (isinstance(uid, str) and _UID.fullmatch(uid) is not None
            and uid not in (".", ".."))


def instances(pool, cfg):
    """Read one pool's inventory through the shell: pool, uid, type, host, port.

    A pool without an adapter yields nothing and one log line. An entry is
    left out, with a log line, when its port is missing or not an integer, or
    when its uid is not a plain name. What the shell read raises propagates.
    """
    record = POOLS.get(pool)
    if record is None:
        log_note(pool, None, "profile_skip_no_adapter")
        return []
    url = cfg["shell_url"].rstrip("/") + record.status
    with urllib.request.urlopen(url, timeout=SHELL_TIMEOUT) as resp:
        body = json.loads(resp.read())
    found = []
    for uid, proxy in record.adapt(body):
        parsed = urlsplit(proxy)
        try:
            port = parsed.port
        except ValueError:
            port = None
        if not isinstance(port, int):
            log_note(pool, uid, "profile_skip_bad_port")
            continue
        if not _valid_uid(uid):
            log_note(pool, uid, "profile_skip_bad_uid")
            continue
        host = parsed.hostname
        found.append({"pool": pool, "uid": uid, "type": parsed.scheme,
                      "host": LOOPBACK if host in WILDCARD_HOSTS else host,
                      "port": port})
    return found


def node_path(pool, uid, cfg):
    """The WebSocket path of one instance's node; the relay and the listener
    read it here too, so the three cannot disagree."""
    return "/%s/vless/%s/%s" % (cfg["prefix"], pool, uid)


def node_name(pool, uid):
    """The node's name; the mihomo listener is named after it."""
    return POOLS[pool].prefix + uid


def _node(cfg, name, path):
    return {"name": name, "type": "vless", "server": cfg["public_host"],
            "port": cfg["public_port"], "uuid": cfg["vless_uuid"], "udp": False,
            "tls": True, "network": "ws", "ws-opts": {"path": path}}


def build_profile_from(found, cfg):
    """The subscription as JSON text for the instances given per pool id, in
    the order listed. A pool without instances gets no nodes and no group."""
    nodes, groups = [], []
    for pool in POOLS:
        listed = found.get(pool) or []
        if not listed:
            continue
        names = [node_name(pool, inst["uid"]) for inst in listed]
        nodes += [_node(cfg, name, node_path(pool, inst["uid"], cfg))
                  for name, inst in zip(names, listed)]
        groups.append({"name": POOLS[pool].group, "type": "select", "proxies": names})
    groups.append({"name": PROXY_GROUP, "type": "select",
                   "proxies": [group["name"] for group in groups]})
    return json.dumps({"proxies": nodes, "proxy-groups": groups,
                       "rules": ["MATCH,%s" % PROXY_GROUP]}, indent=2)


def build_profile(cfg):
    """The subscription as JSON text, built from the instances alive now.

    What the shell read raises propagates.
    """
    return build_profile_from({pool: instances(pool, cfg) for pool in POOLS}, cfg)
