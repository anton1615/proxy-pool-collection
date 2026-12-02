"""The gateway's own mihomo instance: listener ports, config, child, reload, verify.

Every pool instance gets one VLESS listener on a port assigned when it is
first seen and kept from then on. The pool/uid to port map lives in the state
directory, so an unchanged instance keeps a value-equal listener and its live
connections across reloads. One reconcile fetches the instances through the
shell, writes the config, and reloads the controller with PUT /configs. The
reload counts only when a plain GET on each listener's WebSocket path is
answered, because mihomo answers 204 even when a listener could not bind. The
instances whose listeners answered are the applied inventory, and the relay
reads only that snapshot.

The log never carries the prefix.
"""
import http.client
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from time import monotonic, sleep

from .log import log_note
from .profile import LOOPBACK, POOLS, instances, node_name, node_path

CONFIG_NAME = "config.json"
PORTS_NAME = "ports.json"
PID_NAME = "mihomo.pid"
VLESS_USER = "owner"
READY_TIMEOUT = 60        # seconds the child gets to answer /version: on a slow disk its start takes about that
REAP_TIMEOUT = 5          # seconds a signalled earlier instance gets to release its ports
EXIT_TIMEOUT = 5          # seconds the child gets to end after SIGTERM
CONTROLLER_TIMEOUT = 5
RELOAD_TIMEOUT = 30       # seconds a reload gets to answer: mihomo answers once the whole config is applied
LISTENER_TIMEOUT = 2
EMPTY_HOLD = 900          # seconds an emptied pool keeps its listeners
DEAD_INTERVAL = 30        # least seconds between two reconciles a dead report triggered


def fetch(cfg):
    """Every served pool's instances keyed "pool/uid", or None when a pool's status could not be read."""
    fetched = {}
    for pool in cfg.get("pools", POOLS):
        try:
            found = instances(pool, cfg)
        except (OSError, ValueError, http.client.HTTPException):
            log_note("status_unreadable", pool)
            return None
        for inst in found:
            fetched["%s/%s" % (inst["pool"], inst["uid"])] = inst
    return fetched


def assign_ports(target, ports, base, maximum):
    """The port map for target: an instance keeps its port and a new one takes the
    lowest free port from base up to maximum. None when the range holds no more."""
    assigned = {key: port for key, port in ports.items() if key in target}
    used = set(assigned.values())
    free = (port for port in range(base, maximum + 1) if port not in used)
    for key in sorted(target.keys() - assigned.keys()):
        try:
            assigned[key] = next(free)
        except StopIteration:
            return None
    return assigned


def build_config(target, ports, cfg):
    """mihomo's config for one inventory: a proxy and a pinned VLESS listener per
    instance, the controller on loopback, and MATCH,DIRECT as the only rule."""
    proxies, listeners = [], []
    for key in sorted(target):
        inst = target[key]
        name = node_name(inst["pool"], inst["uid"])
        proxies.append({"name": name, "type": inst["type"], "server": inst["host"], "port": inst["port"]})
        listeners.append({"name": name, "type": "vless", "listen": LOOPBACK, "port": ports[key],
                          "users": [{"username": VLESS_USER, "uuid": cfg["vless_uuid"]}],
                          "ws-path": node_path(inst["pool"], inst["uid"], cfg),
                          "allow-insecure": True, "proxy": name})
    return {"external-controller": "%s:%d" % (LOOPBACK, cfg["controller_port"]),
            "proxies": proxies, "listeners": listeners, "rules": ["MATCH,DIRECT"]}


def _write(path, text):
    """Replace path with text through a 0600 temporary file, so a restart never reads half a file."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _unlink(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _read_json(path):
    """The JSON object at path, or {} when there is none yet."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def _status(port, method, path, body=None, timeout=CONTROLLER_TIMEOUT):
    """The HTTP status a loopback port answers, or None when it answers nothing."""
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        conn.request(method, path, body=body,
                     headers={"Content-Type": "application/json"} if body else {})
        resp = conn.getresponse()
        resp.read()
        return resp.status
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _exe(pid):
    """The program a pid runs, or None when the link cannot be read: not ours to judge."""
    try:
        return os.readlink("/proc/%d/exe" % pid).removesuffix(" (deleted)")
    except OSError:
        return None


def _binary(name):
    """The configured binary as /proc/<pid>/exe would name it; None when it is not installed."""
    if not name:
        return None
    path = name if os.sep in name else shutil.which(name)
    return os.path.realpath(path) if path else None


class Mihomo:
    """The gateway's mihomo instance: its ports, config, child, and applied inventory.

    listeners is the snapshot the relay reads: pool/uid -> port for every
    instance whose listener answered the last reload. It is replaced, never
    mutated, so the relay reads it without the lock.
    """

    def __init__(self, cfg):
        self.cfg = cfg
        state = cfg["state_dir"]
        os.makedirs(state, mode=0o700, exist_ok=True)
        self.config_path = os.path.join(state, CONFIG_NAME)
        self.ports_path = os.path.join(state, PORTS_NAME)
        self.pid_path = os.path.join(state, PID_NAME)
        # ports assigns every instance its port for good; applied holds the verified instances.
        self.ports = _read_json(self.ports_path)
        self.applied = {}
        self.listeners = {}
        self.proc = None
        self._config = None
        # True once the child answered /version: a child that has not is no controller yet.
        self._ready = False
        # Nothing is proven until a reload is verified: at start, after a child
        # restart, and after a reload that failed.
        self._unproven = True
        self._empty_since = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def start(self):
        """Handle a pid left by an earlier run, bring the child up, and start the reconcile thread."""
        self._reap_stale()
        self._ensure_child()
        self._thread = threading.Thread(target=self._loop, name="mihomo-reconcile", daemon=True)
        self._thread.start()

    def close(self):
        """Stop the reconcile thread and terminate the child."""
        self._stop.set()
        self._wake.set()
        # The child ends before the lock is taken: a reconcile holding the lock would
        # hold this exit past the service manager's stop timeout, and a gateway killed
        # then leaves its child on the ports.
        self._end(self.proc)
        with self._lock:
            self._end(self.proc)
            _unlink(self.pid_path)
        if self._thread is not None:
            self._thread.join(EXIT_TIMEOUT)

    def _end(self, proc):
        """SIGTERM the child, SIGKILL it after EXIT_TIMEOUT; one that already ended is left alone."""
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=EXIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def report_dead(self):
        """The relay calls this when a listener connection is refused."""
        self._wake.set()

    def reconcile(self):
        """Make mihomo's listeners match the pools' instances.

        True when the applied inventory equals the fetched one.
        """
        with self._lock:
            return self._reconcile()

    def _reconcile(self):
        if self._stop.is_set():
            return False
        if not self._ensure_child():
            return False
        fetched = fetch(self.cfg)
        if fetched is None:
            return False
        target, held = self._hold_emptied(fetched)
        if not self._unproven and target == self.applied:
            return not held
        ports = assign_ports(target, self.ports, self.cfg["listener_port_base"], self.cfg["listener_port_max"])
        if ports is None:
            log_note("listener_ports_exhausted")
            return False
        config = build_config(target, ports, self.cfg)
        self._write_config(config)
        _write(self.ports_path, json.dumps(ports, indent=1, sort_keys=True))
        self.ports = ports
        # The payload is the file's text: it needs no safe-path setting on the controller.
        payload = json.dumps({"payload": self._config})
        if not self._reload(payload):
            self._unproven = True
            log_note("controller_reload_failed")
            return False
        self._apply(config, target, ports)
        return self.applied.keys() == fetched.keys()

    def _write_config(self, config):
        self._config = json.dumps(config, indent=2)
        _write(self.config_path, self._config)

    def _apply(self, config, target, ports):
        """The applied inventory is the subset whose listener answered; the
        relay's snapshot swaps with it."""
        by_name = {listener["name"]: listener for listener in config["listeners"]}
        verified = {}
        for key, inst in target.items():
            listener = by_name[node_name(inst["pool"], inst["uid"])]
            if _status(listener["port"], "GET", listener["ws-path"], timeout=LISTENER_TIMEOUT) is not None:
                verified[key] = inst
            else:
                log_note("listener_unbound", inst["pool"], inst["uid"])
        self.applied = verified
        self.listeners = {key: ports[key] for key in verified}
        self._unproven = False

    def _hold_emptied(self, fetched):
        """Keep an emptied pool's applied instances for EMPTY_HOLD seconds: a pool
        that restarts reports empty before its instances are back. The inventory
        to apply, and whether anything was kept."""
        target = dict(fetched)
        now, held = monotonic(), False
        for pool in POOLS:
            kept = [key for key, inst in self.applied.items() if inst["pool"] == pool]
            if not kept or any(inst["pool"] == pool for inst in fetched.values()):
                self._empty_since.pop(pool, None)
            elif now - self._empty_since.setdefault(pool, now) < EMPTY_HOLD:
                log_note("pool_empty_kept", pool)
                target.update({key: self.applied[key] for key in kept})
                held = True
        return target, held

    def _ensure_child(self):
        """False when a child is configured and cannot be readied: the reload would reach no controller."""
        if not self.cfg["mihomo_bin"]:
            return True
        if self.proc is not None and self.proc.poll() is None:
            return self._ready or self._await_child()
        return self._start_child()

    def _start_child(self):
        """Run the child on a config the gateway wrote, record its pid, and wait for /version."""
        if self._config is None:
            self._write_config(build_config({}, {}, self.cfg))
        self._unproven = True
        # A respawned child has answered nothing yet, whatever the child it replaces had answered.
        self._ready = False
        try:
            self.proc = subprocess.Popen([self.cfg["mihomo_bin"], "-f", self.config_path])
        except OSError:
            log_note("child_start_failed")
            return False
        _write(self.pid_path, "%d\n" % self.proc.pid)
        return self._await_child()

    def _await_child(self):
        """Wait for the child's controller; True once /version answered."""
        deadline = monotonic() + READY_TIMEOUT
        while _status(self.cfg["controller_port"], "GET", "/version") is None:
            if self.proc.poll() is not None or monotonic() >= deadline:
                log_note("child_not_ready")
                return False
            sleep(0.05)
        self._ready = True
        return True

    def _reload(self, payload):
        """Send the reload; True on the 204 that says it was applied. A reload that
        got no answer is asked again once the controller answers /version: mihomo
        applies a config before it answers, and that answer can be late or lost."""
        port = self.cfg["controller_port"]
        status = _status(port, "PUT", "/configs", payload, timeout=RELOAD_TIMEOUT)
        if status is not None:
            return status == 204
        deadline = monotonic() + RELOAD_TIMEOUT
        while _status(port, "GET", "/version", timeout=1) is None:
            if self._stop.is_set() or monotonic() >= deadline:
                return False
            sleep(0.05)
        return not self._stop.is_set() and \
            _status(port, "PUT", "/configs", payload, timeout=RELOAD_TIMEOUT) == 204

    def _reap_stale(self):
        """Signal the pid an earlier run left only when it runs the configured binary:
        after a crash or a reboot the number can be another process's."""
        pid = None
        try:
            with open(self.pid_path, encoding="utf-8") as fh:
                pid = int(fh.read())
        except (OSError, ValueError):
            pass
        if pid is not None:
            want = _binary(self.cfg["mihomo_bin"])
            if want is not None and _exe(pid) == want:
                # The earlier instance must release the controller and the listener ports first.
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = monotonic() + REAP_TIMEOUT
                while _exe(pid) is not None and monotonic() < deadline:
                    sleep(0.05)
            else:
                log_note("stale_pid_left_alone pid=%d" % pid)
        _unlink(self.pid_path)

    def _loop(self):
        """One reconcile per dead report, never two within DEAD_INTERVAL seconds:
        a burst of refused connections is one request, and nothing polls."""
        while not self._stop.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                self.reconcile()
            except Exception as exc:
                # The type alone: a message could carry anything. The thread outlives one bad run.
                log_note("reconcile_error_" + type(exc).__name__)
            self._stop.wait(DEAD_INTERVAL)
            # A report that came in during the run and the pause is answered by that run.
            self._wake.clear()
