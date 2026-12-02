"""The gateway's config: its schema, its validation, and the loader.

No default lives in the checkout: the repository scanner reads every
file under webui/, so the runtime config lives elsewhere.
"""
import json
import re
from .profile import POOLS

KEYS = ("prefix", "vless_uuid", "basic_user", "basic_pass", "age_recipient",
        "shell_url", "public_host", "public_port", "http_port", "relay_port",
        "state_dir", "mihomo_bin", "controller_port", "listener_port_base",
        "listener_port_max", "http_max_connections", "relay_max_connections",
        "header_timeout", "idle_timeout", "max_body_bytes")
UUID_KEYS = ("prefix", "vless_uuid")
INT_KEYS = ("public_port", "http_port", "relay_port", "controller_port",
            "listener_port_base", "listener_port_max", "http_max_connections",
            "relay_max_connections", "header_timeout", "idle_timeout", "max_body_bytes")
STRING_KEYS = tuple(key for key in KEYS if key not in INT_KEYS)
# Values the example config carries; a config still holding one does not start.
PLACEHOLDERS = ("REPLACE_ME", "example.com", "your Funnel hostname",
                "00000000-0000-4000-8000-000000000000", "00000000-0000-4000-8000-000000000001")

_UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
# Bech32 body of an X25519 recipient: 52 data characters and a 6-character checksum.
_AGE_RECIPIENT = re.compile(r"age1[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{58}")

# The ports Funnel serves HTTPS on.
FUNNEL_HTTPS_PORTS = (443, 8443, 10000)


class ConfigError(Exception):
    """A config the gateway refuses to start on."""


def validate(cfg):
    """Raise ConfigError unless cfg holds every key with a valid value."""
    if not isinstance(cfg, dict):
        raise ConfigError("config must be a JSON object")
    for key in KEYS:
        if key not in cfg:
            raise ConfigError("missing key %s" % key)
    for key in STRING_KEYS:
        value = cfg[key]
        if not isinstance(value, str):
            raise ConfigError("%s must be a string" % key)
        if any(placeholder in value for placeholder in PLACEHOLDERS):
            raise ConfigError("%s still holds an example value" % key)
    for key in UUID_KEYS:
        if not _UUID.fullmatch(cfg[key]):
            raise ConfigError("%s must be a UUID" % key)
    if cfg["prefix"].lower() != cfg["prefix"]:
        raise ConfigError("prefix must be lowercase")
    if not cfg["basic_pass"]:
        raise ConfigError("basic_pass must not be empty")
    if not _AGE_RECIPIENT.fullmatch(cfg["age_recipient"]):
        raise ConfigError("age_recipient must be an age1 recipient")
    for key in INT_KEYS:
        if not isinstance(cfg[key], int) or isinstance(cfg[key], bool):
            raise ConfigError("%s must be an integer" % key)
    # The pools the gateway serves; a config names a subset to retire a pool.
    pools = cfg.get("pools", list(POOLS))
    if (not isinstance(pools, list) or not pools
            or not all(isinstance(pool, str) and pool in POOLS for pool in pools)
            or len(set(pools)) != len(pools)):
        raise ConfigError("pools must be a non-empty list of known pool ids, each at most once")
    cfg["pools"] = list(pools)
    # Funnel on: the gateway publishes its two listeners at start. Off: it
    # withdraws them and serves nothing; the shell and the pool APIs answer on
    # the tailnet as they always did.
    funnel = cfg.get("funnel", True)
    if not isinstance(funnel, bool):
        raise ConfigError("funnel must be true or false")
    cfg["funnel"] = funnel
    https_port = cfg.get("funnel_https_port", 443)
    if (not isinstance(https_port, int) or isinstance(https_port, bool)
            or https_port not in FUNNEL_HTTPS_PORTS):
        raise ConfigError("funnel_https_port must be one of %s" % ", ".join(map(str, FUNNEL_HTTPS_PORTS)))
    cfg["funnel_https_port"] = https_port
    if cfg["listener_port_base"] <= cfg["controller_port"] <= cfg["listener_port_max"]:
        # A listener on the controller's port cannot bind, yet the controller answers its proof.
        raise ConfigError("controller_port must lie outside the listener port range")
    return cfg


def load_config(path):
    """Read the JSON config at path and validate it."""
    with open(path, encoding="utf-8") as fh:
        try:
            cfg = json.load(fh)
        except ValueError as exc:
            raise ConfigError("%s: %s" % (path, exc)) from None
    return validate(cfg)
