#!/usr/bin/env python3
"""Start the public gateway: load the config, bind both loopback ports, bring
mihomo up, start the relay, serve.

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
from .relay import Relay
from .server import LOOPBACK, GatewayServer


def start(cfg, mihomo=None):
    """Bind the HTTP port and the relay port on loopback; nothing serves yet."""
    http = GatewayServer(cfg["http_port"], cfg, mihomo)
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
        mihomo = Mihomo(cfg)
        http, relay = start(cfg, mihomo)
    except (OSError, ValueError, config.ConfigError) as exc:
        raise SystemExit("gateway: %s" % exc)
    # systemctl stop sends SIGTERM: it must end the gateway the way Ctrl-C does,
    # or the child mihomo is left running.
    signal.signal(signal.SIGTERM, _interrupt)
    ws_relay = Relay(relay, cfg, mihomo)

    try:
        mihomo.start()
        mihomo.reconcile()
        ws_relay.start()
        sys.stderr.write("ppc gateway on http://%s:%d, relay %s:%d\n" % (
            *http.server_address[:2], *relay.getsockname()[:2]))
        http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # The relay closes the listening socket it was given.
        ws_relay.close()
        mihomo.close()
        http.server_close()


if __name__ == "__main__":
    main()
