#!/usr/bin/env python3
"""Start the public gateway: load the config, bind both loopback ports, bring
mihomo up, serve.

Usage: PPC_GATEWAY_CONFIG=/path/outside/the/checkout python3 webui/gateway/main.py
"""
import os
import signal
import socket
import sys

if __package__ in (None, ""):
    # Run as a script: import the package the same way tests and -m do.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "gateway"

from . import config
from .mihomo import Mihomo
from .server import LOOPBACK, GatewayServer


def start(cfg):
    """Bind the HTTP port and the relay port on loopback; nothing serves yet."""
    http = GatewayServer(cfg["http_port"], cfg)
    relay = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # No SO_REUSEADDR: two bound, non-listening sockets that both set it share
    # a port on Linux, and a second gateway must stop at this bind.
    try:
        relay.bind((LOOPBACK, cfg["relay_port"]))
    except OSError:
        relay.close()
        http.server_close()
        raise
    return http, relay


def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    path = os.environ.get("PPC_GATEWAY_CONFIG")
    if not path:
        raise SystemExit("PPC_GATEWAY_CONFIG is not set")
    try:
        cfg = config.load_config(path)
        http, relay = start(cfg)
        mihomo = Mihomo(cfg)
    except (OSError, ValueError, config.ConfigError) as exc:
        raise SystemExit("gateway: %s" % exc)
    # systemctl stop sends SIGTERM: it must end the gateway the way Ctrl-C does,
    # or the child mihomo is left running.
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        mihomo.start()
        mihomo.reconcile()
        sys.stderr.write("ppc gateway on http://%s:%d, relay %s:%d\n" % (
            *http.server_address[:2], *relay.getsockname()[:2]))
        http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        mihomo.close()
        http.server_close()
        relay.close()


if __name__ == "__main__":
    main()
