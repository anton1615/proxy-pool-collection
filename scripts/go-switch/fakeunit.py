#!/usr/bin/env python3
"""Tiny stand-in for a pool unit: an HTTP server that says who it is on /health.

    fakeunit.py KIND ROLE PORT [--child] [--ignore-term] [--exit-after SECONDS]

KIND is py or go. Behaviour switches are empty files in the directory FAKE_FLAGS
names (next to this script when unset), so a test can change a unit between runs
without touching its command line: fail-go-ROLE (a go unit that exits at once),
fail-health-ROLE (/health answers 500), fail-probe-ROLE (/probe answers 500),
crash-go-ROLE (a go unit that dies after 3s), stubborn-go-ROLE (a go unit
whose child ignores TERM). --child leaves a `sleep` behind when the unit dies.
"""

import http.server
import json
import os
import signal
import subprocess
import sys
import threading

kind, role, port = sys.argv[1], sys.argv[2], int(sys.argv[3])
opts = sys.argv[4:]
flags = set(os.listdir(os.environ.get("FAKE_FLAGS") or os.path.dirname(os.path.abspath(__file__))))
if kind == "go" and f"fail-go-{role}" in flags:
    sys.exit(1)
child = subprocess.Popen(["sleep", "987.654"]) if "--child" in opts else None
if kind == "go" and f"stubborn-go-{role}" in flags:
    child = subprocess.Popen(["sh", "-c", 'trap "" TERM; exec sleep 765.432'])
if "--ignore-term" in opts:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if "--exit-after" in opts:
    threading.Timer(float(opts[opts.index("--exit-after") + 1]), os._exit, [0]).start()
if kind == "go" and f"crash-go-{role}" in flags:
    threading.Timer(3, os._exit, [3]).start()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        bad = kind == "go" and ((self.path == "/health" and f"fail-health-{role}" in flags)
                                or (self.path == "/probe" and f"fail-probe-{role}" in flags))
        body = json.dumps({"unit": kind, "role": role, "pid": os.getpid(),
                           "child": child.pid if child else None}).encode()
        self.send_response(500 if bad else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
