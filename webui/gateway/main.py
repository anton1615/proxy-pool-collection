#!/usr/bin/env python3
"""Start the public gateway: load the config, bind both loopback ports, bring
mihomo up, start the relay, publish both listeners on Funnel, serve. With
`funnel` off in the config it withdraws the listeners and serves nothing.

Usage: PPC_GATEWAY_CONFIG=/path/outside/the/checkout python3 webui/gateway/main.py
"""
import json
import os
import signal
import socket
import subprocess
import sys

if __package__ in (None, ""):
    # Run as a script: import the package the same way tests and -m do.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "gateway"

from . import config
from .mihomo import Mihomo
from .profile import LOOPBACK
from .relay import Relay
from .server import GatewayServer


def start(cfg, mihomo=None):
    """Bind the HTTP port and the relay port on loopback; nothing serves yet."""
    http = GatewayServer(cfg["http_port"], cfg, mihomo)
    relay_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # No SO_REUSEADDR: two bound, non-listening sockets that both set it share
    # a port on Linux, and a second gateway must stop at this bind.
    try:
        relay_sock.bind((LOOPBACK, cfg["relay_port"]))
    except OSError:
        relay_sock.close()
        http.server_close()
        raise
    return http, relay_sock


def funnel(cfg, run=subprocess.run):
    """Publish both Funnel listeners, or withdraw them once the config turns
    Funnel off. Raises OSError when tailscale refuses a command."""
    http, tcp = "http://127.0.0.1:%d" % cfg["http_port"], "tcp://127.0.0.1:%d" % cfg["relay_port"]
    listeners = (("--https=%d" % cfg["funnel_https_port"], "Web", http),
                 ("--tls-terminated-tcp=%d" % cfg["public_port"], "TCP", tcp))

    def tailscale(*args):
        done = run(["tailscale"] + list(args), capture_output=True, text=True)
        if done.returncode != 0:
            lines = (done.stderr.strip() or done.stdout.strip()).splitlines()
            raise OSError("tailscale refused '%s': %s" % (
                " ".join(args), lines[-1] if lines else "exit %d" % done.returncode))
        return done.stdout

    if cfg["funnel"]:
        for flag, _, target in listeners:
            tailscale("funnel", "--bg", flag, target)
        return
    # tailscale refuses to turn off a listener that is already down, so ask first.
    served = json.loads(tailscale("serve", "status", "--json"))
    for flag, kind, _ in listeners:
        # Web keys read "<host>:<port>"; TCP keys are the bare port.
        if any(key.rsplit(":", 1)[-1] == flag.split("=")[1] for key in served.get(kind) or {}):
            tailscale("funnel", flag, "off")

def _interrupt(signum, frame):
    raise KeyboardInterrupt


def main():
    path = os.environ.get("PPC_GATEWAY_CONFIG")
    if not path:
        raise SystemExit("PPC_GATEWAY_CONFIG is not set")
    try:
        cfg = config.load_config(path)
        if not cfg["funnel"]:
            # Nothing to serve: the shell and the pool APIs answer on the tailnet.
            funnel(cfg)
            sys.stderr.write("ppc gateway: funnel is off in the config; both listeners "
                             "withdrawn, nothing served\n")
            signal.signal(signal.SIGTERM, _interrupt)
            try:
                while True:
                    signal.pause()
            except KeyboardInterrupt:
                return
        mihomo = Mihomo(cfg)
        http, relay_sock = start(cfg, mihomo)
        # Published once both ports are bound, so Funnel never forwards into a refusal.
        funnel(cfg)
    except (OSError, ValueError, config.ConfigError) as exc:
        raise SystemExit("gateway: %s" % exc)
    # systemctl stop sends SIGTERM: it must end the gateway the way Ctrl-C does,
    # or the child mihomo is left running.
    signal.signal(signal.SIGTERM, _interrupt)
    relay = Relay(relay_sock, cfg, mihomo)

    try:
        mihomo.start()
        mihomo.reconcile()
        relay.start()
        sys.stderr.write("ppc gateway on http://%s:%d, relay %s:%d\n" % (
            *http.server_address[:2], *relay.sock.getsockname()[:2]))
        http.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # The relay closes the listening socket it was given.
        relay.close()
        mihomo.close()
        http.server_close()


if __name__ == "__main__":
    main()
