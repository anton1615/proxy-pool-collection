"""The gateway's relay port: WebSocket handshakes in, one mihomo listener out.

Funnel's TLS-terminated TCP passthrough hands the relay the plaintext stream
of each proxied connection. The relay reads the handshake, takes the instance
from the path, replays the bytes it read to that instance's VLESS listener,
and splices both directions. The listener checks the VLESS UUID; the relay
never sees it. The relay answers by itself only when nothing is relayed: a
request it does not serve gets one empty 404, a listener that refuses its
connection one 502; a head that never ends is just closed.

The log carries one line per answered connection, a relayed one with its pool and uid, never the path.
"""
import hmac
import selectors
import socket
import threading
import time

from .log import log_event
from .profile import LOOPBACK, node_path

# A head is read in blocks of RECV and no further than MAX_HEAD_BYTES.
RECV = 4096
MAX_HEAD_BYTES = 65536
CHUNK = 65536
HEAD_END = b"\r\n\r\n"
NOT_FOUND = b"HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
BAD_GATEWAY = b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
KEEPALIVE = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


def _read_head(sock, deadline):
    """Every byte read through the end of the header block, anything after it
    that arrived in the same block included. None when the head does not end
    by the deadline or within MAX_HEAD_BYTES, or the peer ends first."""
    data = bytearray()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sock.settimeout(remaining)
        try:
            block = sock.recv(RECV)
        except TimeoutError:
            return None
        if not block:
            return None
        data += block
        if data.find(HEAD_END, max(0, len(data) - len(block) - 3)) >= 0:
            return bytes(data)
        if len(data) > MAX_HEAD_BYTES:
            return None


def _path_segments(target):
    """The path segments of an origin-form target, or None when the target is
    not one: not ASCII, not a single leading slash, percent-encoded, or with an
    empty, "." or ".." segment. The query is not looked at."""
    path = target.partition(b"?")[0]
    if not path.startswith(b"/") or not path.isascii() or b"%" in path:
        return None
    segments = path[1:].split(b"/")
    if any(seg in (b"", b".", b"..") for seg in segments):
        return None
    return segments


def _upgrades(lines):
    """True when a header line upgrades the connection to websocket."""
    for line in lines:
        name, colon, value = line.partition(b":")
        if colon and name.strip().lower() == b"upgrade" and value.strip().lower() == b"websocket":
            return True
    return False


def _status_of(answer):
    """The status code of the response head a listener answered, or 502 when
    it answered no whole head with a status line."""
    if answer is not None:
        parts = answer.split(b"\r\n", 1)[0].split()
        if len(parts) > 1 and parts[1].isdigit():
            return int(parts[1])
    return 502


def _shutdown(sock):
    """End both directions of a socket from another thread: close() alone does not wake a blocked read."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class Relay:
    """The relay port: loopback only, capped at accept, deadline on the handshake."""

    def __init__(self, relay_sock, cfg, mihomo):
        self.sock = relay_sock
        self.cfg = cfg
        self.mihomo = mihomo
        self.header_timeout = cfg["header_timeout"]
        self.idle_timeout = cfg["idle_timeout"]
        self.max_connections = cfg["relay_max_connections"]
        self.live = 0
        # Every socket closes and every socket set is changed under this lock,
        # so close() never shuts down a socket its handler already closed.
        self._lock = threading.Lock()
        self._open = set()
        self._threads = set()
        self._stopping = False
        self._accepting = None

    def start(self):
        """Listen and accept on a thread of its own; returns once the socket listens."""
        self.sock.listen()
        self._accepting = threading.Thread(target=self._accept, name="relay-accept", daemon=True)
        self._accepting.start()

    def close(self):
        """Stop accepting and return once no relay thread remains; live splices are closed."""
        with self._lock:
            # On Linux a thread blocked in accept() is woken by the shutdown, not by the close.
            _shutdown(self.sock)
            self.sock.close()
        if self._accepting is not None:
            self._accepting.join()
        # No handler starts once the accept loop ended: each ends when its sockets do.
        with self._lock:
            self._stopping = True
            for sock in self._open:
                _shutdown(sock)
            threads = list(self._threads)
        for thread in threads:
            thread.join()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                # A connection aborted before accept is skipped. A listener that
                # close() ended is shut down and closed under the lock, so the
                # answer read under the same lock tells the two apart.
                with self._lock:
                    ended = self.sock.fileno() < 0
                if ended:
                    return
                continue
            with self._lock:
                over = self.live >= self.max_connections
                if not over:
                    self.live += 1
                    thread = threading.Thread(target=self._handle, args=(conn,), name="relay", daemon=True)
                    self._threads.add(thread)
            if over:
                conn.close()
                continue
            thread.start()

    def _track(self, sock):
        """Keep a socket of a live connection so close() can end it; one that comes after close() ran is ended here."""
        with self._lock:
            self._open.add(sock)
            late = self._stopping
        if late:
            _shutdown(sock)

    def _listener(self, parts, lines):
        """(pool, uid, port) of the listener a handshake goes to, or None.

        A GET that upgrades, whose target is origin-form with a path component
        equal to the node path of an instance in the snapshot. The query is
        left alone, as the listener's own matcher leaves it.
        """
        if len(parts) != 3 or parts[0] != b"GET" or not _upgrades(lines):
            return None
        segments = _path_segments(parts[1])
        if segments is None or len(segments) != 4:
            return None
        pool, uid = (segment.decode("ascii") for segment in segments[2:])
        # One constant-time comparison carries the secret prefix and the rest of the node path.
        path = parts[1].partition(b"?")[0]
        if not hmac.compare_digest(path, node_path(pool, uid, self.cfg).encode("ascii")):
            return None
        port = self.mihomo.listeners.get(pool + "/" + uid)
        if port is None:
            return None
        return pool, uid, port

    def _handle(self, conn):
        """One connection: read the handshake, carry it to its listener, splice, log once."""
        started = time.monotonic()
        upstream, method, route, status, pool, uid = None, "-", None, None, None, None
        try:
            self._track(conn)
            head = _read_head(conn, started + self.header_timeout)
            if head is None:
                # Not a whole head inside its deadline or size: nothing is answered.
                return
            lines = head.partition(HEAD_END)[0].split(b"\r\n")
            parts = lines[0].split()
            if parts and parts[0].isalpha():
                method = parts[0].decode("ascii")
            found = self._listener(parts, lines[1:])
            if found is None:
                route, status = "rejected", 404
                conn.sendall(NOT_FOUND)
                return
            pool, uid, port = found
            route, status = "relay", 502
            try:
                upstream = socket.create_connection((LOOPBACK, port), timeout=self.header_timeout)
            except OSError:
                # A listener that cannot be connected to may mean the child is down: wake one reconcile.
                self.mihomo.report_dead()
                conn.sendall(BAD_GATEWAY)
                return
            self._track(upstream)
            upstream.sendall(head)
            answer = _read_head(upstream, time.monotonic() + self.header_timeout)
            status = _status_of(answer)
            if status != 101:
                return
            conn.sendall(answer)
            self._splice(conn, upstream)
        except OSError:
            # A reset, a timeout, a peer gone: the connection is over either way.
            pass
        finally:
            with self._lock:
                for sock in (conn, upstream):
                    if sock is not None:
                        sock.close()
                        self._open.discard(sock)
                self.live -= 1
                self._threads.discard(threading.current_thread())
            if status is not None:
                log_event("relay", method, route, status, time.monotonic() - started, pool=pool, uid=uid)

    def _splice(self, conn, upstream):
        """Carry bytes each way until both sides have ended or idle_timeout passes with no byte.

        The first EOF ends the other side's write side; its own direction then
        runs to its EOF or the idle timeout.
        """
        for sock in (conn, upstream):
            sock.setsockopt(*KEEPALIVE)
            sock.settimeout(self.idle_timeout)
        deadline = time.monotonic() + self.idle_timeout
        with selectors.DefaultSelector() as sel:
            sel.register(conn, selectors.EVENT_READ, upstream)
            sel.register(upstream, selectors.EVENT_READ, conn)
            while sel.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                for key, _ in sel.select(remaining):
                    data = key.fileobj.recv(CHUNK)
                    if not data:
                        key.data.shutdown(socket.SHUT_WR)
                        sel.unregister(key.fileobj)
                        continue
                    key.data.sendall(data)
                    deadline = time.monotonic() + self.idle_timeout
