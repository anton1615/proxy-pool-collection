"""Public HTTP port of the gateway: prefix gate, Basic auth, subscription, forwarding to the shell.

Every request meets the gate first. A target outside the grammar, or one whose
first path segment is not the secret prefix, gets an empty 404 and no upstream
contact. Two paths under the prefix ask for no credential: the subscription,
/<prefix>/sub, answers with the profile sealed to the owner's age key once
mihomo has proven the pools' current inventory, and 502 when it has not; the
VPNGate document, /<prefix>/vpngate, answers the Worker's mihomo document
built from the hub's publish files, sealed the same way. Under
the prefix, any other request without the Basic credential gets an empty 401.
What passes goes to Handler._under_prefix, where routes are added by path;
what no route claims is carried to the shell unchanged, and the shell's answer
is carried back with its links put under the prefix.

The log never carries the prefix, a query, a credential, or a request line.
"""
import base64
import hmac
import http.client
import io
import re
import socket
import sys
import threading
import time
import urllib.parse

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import ageenc, profile, vpngate
from .log import log_event, log_note
from .profile import LOOPBACK
# Inside this package `server` names the shell, webui/server.py, whose allowlists the gateway forwards.
import server as shell

SAFE_HEADERS = (("Referrer-Policy", "no-referrer"),
                ("X-Content-Type-Options", "nosniff"),
                ("Cache-Control", "no-store"))
CHALLENGE = 'Basic realm="ppc", charset="UTF-8"'
# The shell's own wait for its upstreams.
SHELL_TIMEOUT = 30
# The shell page and pools.js are rewritten only with these content types.
PAGE_TYPES = ("text/html", "application/javascript", "text/javascript")
_SAFE_NAMES = frozenset(name for name, _ in SAFE_HEADERS)
_TAB_PATH = re.compile(rb'("path"\s*:\s*")(/[^"]*")')


def split_target(target):
    """Split a request target into (first segment, rest, query), or None.

    None for a target outside the grammar: not origin-form, not ASCII, a
    percent-encoded path, or an empty, "." or ".." path segment. The query
    is never decoded here, so it may carry percents. One trailing slash is
    the directory form and is kept. The pieces are what gets forwarded;
    nothing is parsed a second time.
    """
    if not target.startswith("/") or not target.isascii():
        return None
    path, _, query = target.partition("?")
    if "%" in path:
        return None
    segments = path[1:].split("/")
    directory = segments[-1] == ""
    if directory:
        segments.pop()
    if not segments or any(seg in ("", ".", "..") for seg in segments):
        return None
    rest = "/".join(segments[1:])
    if directory and rest:
        rest += "/"
    return segments[0], rest, query


def forward_headers(hdrs, prefix_path):
    """Keep the shell's response allowlist; put a same-origin Location under the prefix.

    Cache-Control is the gateway's own and Content-Length is the length of
    what the gateway answers, so neither comes from the shell. A Location
    that is not a path (another origin, or protocol-relative) is dropped.
    """
    extra = {name: hdrs.get(name) for name in shell.FORWARD_RESP_HEADERS
             if name not in _SAFE_NAMES and name != "Content-Length" and hdrs.get(name) is not None}
    loc = hdrs.get("Location")
    if loc and loc.startswith("/") and not loc.startswith("//"):
        extra["Location"] = prefix_path + loc
    return extra


def rewrite_body(body, rest, prefix):
    """Put the shell page's script source, or every tab path of pools.js, under the prefix."""
    if rest == "":
        return body.replace(b'src="/pools.js"', b'src="/' + prefix + b'/pools.js"')
    return _TAB_PATH.sub(lambda m: m.group(1) + b"/" + prefix + m.group(2), body)


class _DeadlineIO(socket.SocketIO):
    """Socket reader that arms the remaining header time before every recv."""

    def __init__(self, sock):
        super().__init__(sock, "r")
        self.sock = sock
        self.deadline = None

    def readinto(self, b):
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("header deadline")
            self.sock.settimeout(remaining)
        return super().readinto(b)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = ""
    sys_version = ""
    error_message_format = ""

    def setup(self):
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_DeadlineIO(self.connection))

    def handle_one_request(self):
        self._started = time.monotonic()
        self._route, self._path, self._event = "rejected", "", "request"
        self.rfile.raw.deadline = self._started + self.server.header_timeout
        super().handle_one_request()

    def parse_request(self):
        try:
            return super().parse_request()
        finally:
            # Headers are in: the body and the response run without their deadline.
            self.rfile.raw.deadline = None
            self.connection.settimeout(self.timeout)

    def _dispatch(self):
        # The stdlib collapses a leading // in self.path before any handler
        # runs, so the target comes from the raw request line, split the way
        # the stdlib split it: decoded first, then on str whitespace.
        raw = self.raw_requestline.decode("iso-8859-1").split()[1]
        target = split_target(raw)
        if target is None or not hmac.compare_digest(target[0].encode("ascii"), self.server.prefix):
            return self._send(404)
        rest, query = target[1], target[2]
        if rest == "sub" and self.command == "GET":
            return self._subscription()
        if rest == "vpngate" and self.command == "GET":
            return self._vpngate(query)
        if not self._authorized():
            return self._send(401, (("WWW-Authenticate", CHALLENGE),))
        self._route, self._path = "proxy", "/" + rest
        if rest == "" and not raw.partition("?")[0].endswith("/"):
            # The bare prefix names the shell's root; nothing is forwarded for it.
            return self._send(301, (("Location", self.server.prefix_path + "/"),))
        self._under_prefix(self.command, rest, query)

    do_GET = do_HEAD = do_POST = do_PUT = _dispatch

    def _under_prefix(self, method, rest, query):
        """A request that passed the gate. Routes are added here, by path."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") or len(lengths) > 1:
            # The gateway and the shell must agree on where the body ends.
            return self._send(400)
        declared = self.headers.get("Content-Length")
        if declared is not None:
            if not (declared.isascii() and declared.isdigit()):
                return self._send(400)
            if int(declared) > self.server.max_body_bytes:
                return self._send(413)
        self._forward(method, rest, query)

    def _subscription(self):
        """The profile sealed to the owner's key, built from the instances mihomo has
        proven; 502 when the pools' current inventory is not proven applied."""
        self._route = "sub"
        manager = self.server.mihomo
        cause, proven = "no_manager", False
        if manager is not None:
            try:
                proven, cause = manager.reconcile(), "inventory_unapplied"
            except Exception as exc:
                # The type alone: a message could carry anything.
                cause = "reconcile_error_" + type(exc).__name__
        if not proven:
            # A profile that hides a missing pool or listener is worse than an error.
            self._event = cause
            return self._send(502)
        found = {}
        for inst in manager.applied.values():
            found.setdefault(inst["pool"], []).append(inst)
        cfg = self.server.cfg
        sealed = ageenc.encrypt(profile.build_profile_from(found, cfg).encode("utf-8"),
                                cfg["age_recipient"])
        return self._send(200, (("Content-Type", "text/plain; charset=utf-8"),), sealed)

    def _vpngate(self, query):
        """The VPNGate subscription: the Worker's parameters over the hub's
        publish files, sealed to the owner's key. A filter that matches
        nothing is 502, missing or empty publish data 503, both empty."""
        self._route = "vpngate"
        params = {k: v[0] for k, v in urllib.parse.parse_qs(query).items() if v}
        kind, text = vpngate.build(self.server.cfg, params)
        if kind != vpngate.DOCUMENT:
            self._event = kind
            return self._send(502 if kind == vpngate.EMPTY_FILTER else 503)
        sealed = ageenc.encrypt(text.encode("utf-8"), self.server.cfg["age_recipient"])
        return self._send(200, (("Content-Type", "text/yaml; charset=utf-8"),), sealed)

    def _forward(self, method, rest, query):
        """Carry the request to the shell as it is and the shell's answer back."""
        srv = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        conn = http.client.HTTPConnection(srv.shell_netloc, timeout=SHELL_TIMEOUT)
        try:
            conn.putrequest(method, "/" + rest + (("?" + query) if query else ""),
                            skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", srv.shell_netloc)
            for name, value in self.headers.items():
                if name in shell.FORWARD_REQ_HEADERS and name != "Content-Length":
                    conn.putheader(name, value)
            if length or body:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            resp = conn.getresponse()
            status, hdrs, data = resp.status, resp.headers, resp.read()
        except (OSError, http.client.HTTPException):
            return self._send(502)
        finally:
            conn.close()
        if status == 200 and hdrs.get_content_type() in PAGE_TYPES and rest in ("", "pools.js"):
            data = rewrite_body(data, rest, srv.prefix)
        self.send_response(status)
        for name, value in forward_headers(hdrs, srv.prefix_path).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        scheme, _, encoded = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            user, colon, password = base64.b64decode(encoded.strip(), validate=True).partition(b":")
        except ValueError:  # binascii.Error is a ValueError
            return False
        if not (colon and user and password):
            return False
        return bool(hmac.compare_digest(user, self.server.user)
                    & hmac.compare_digest(password, self.server.password))

    def _send(self, code, extra=(), body=b""):
        self.send_response(code)
        for name, value in extra:
            self.send_header(name, value)
        if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0":
            # A body left unread would be parsed as the next request on this connection.
            self.close_connection = True
            self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_response(self, code, message=None):
        # The stdlib also sends a Server header here, even with empty versions.
        self.log_request(code)
        self.send_response_only(code, message)
        self.send_header("Date", self.date_time_string())
        for name, value in SAFE_HEADERS:
            self.send_header(name, value)

    def send_error(self, code, message=None, explain=None):
        # The stdlib's message repeats the request line or its method token in the status line.
        super().send_error(code, None, explain)

    def log_request(self, code, size=None, requestline=None):
        log_event(self._event, self.command, self._route, code,
                  time.monotonic() - self._started, path=self._path)

    def log_error(self, fmt, *args):
        pass

    def log_message(self, fmt, *args):
        pass


class GatewayServer(ThreadingHTTPServer):
    """The public HTTP port: loopback only, capped at accept, deadline on headers."""
    # The stdlib's backlog of 5 drops a SYN when connects land together; the relay's listen() already takes the larger default.
    request_queue_size = 128

    def __init__(self, port, cfg, mihomo=None):
        self.cfg = cfg
        self.mihomo = mihomo
        self.prefix = cfg["prefix"].encode("ascii")
        self.prefix_path = "/" + cfg["prefix"]
        self.shell_netloc = urllib.parse.urlsplit(cfg["shell_url"]).netloc
        self.user = cfg["basic_user"].encode("utf-8")
        self.password = cfg["basic_pass"].encode("utf-8")
        self.max_connections = cfg["http_max_connections"]
        self.header_timeout = cfg["header_timeout"]
        self.max_body_bytes = cfg["max_body_bytes"]
        self.live = 0
        self._lock = threading.Lock()
        super().__init__((LOOPBACK, port), Handler)

    def process_request(self, request, client_address):
        with self._lock:
            over = self.live >= self.max_connections
            if not over:
                self.live += 1
        if over:
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._lock:
                self.live -= 1

    def handle_error(self, request, client_address):
        """A client that left before its answer is one line, not a traceback: the
        public port gets scanners that hang up, and a subscription client can give up."""
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            log_note("client_left")
            return
        super().handle_error(request, client_address)
