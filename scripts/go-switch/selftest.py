#!/usr/bin/env python3
"""Switch fake units between Python and Go with ppc-switch and the mode-aware poolsvc-sup.sh.

Every check prints one line; the first failure stops the run with a non-zero exit.
A fake unit listens on one port whichever kind serves it, so each switch proves
the handover and each rollback the way back.

    python3 scripts/go-switch/selftest.py
"""
import fcntl
import json
import os
import pathlib
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
FAKE, TOOL, SUP_SRC = HERE / "fakeunit.py", HERE / "ppc-switch", HERE / "poolsvc-sup.sh"
PY = sys.executable
PY_EXE = r"python[0-9.]*$"
PORTS = {"alpha": 18100, "beta": 18101, "gamma": 18102, "delta": 18103, "plain": 18104}
CHILD = "sleep 987.654"
STUBBORN = "sleep 765.432"
ROWS = [(1, "a"), (2, "b")]
WAL_ROWS = [(1, "A"), (2, "B")]
CFG = '{"who": "python"}\n'


def get(port, path="/health"):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as resp:
            return resp.status, json.loads(resp.read())
    except OSError as exc:
        return 0, {"error": str(exc)}


def running(pattern):
    return subprocess.run(["pgrep", "-f", "--", pattern], capture_output=True, text=True).stdout.split()


def wait_for(fn, timeout=20, what=""):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what or fn}")


def check(label, ok, detail=""):
    if not ok:
        raise AssertionError(f"FAILED: {label}" + (f"\n{detail}" if detail else ""))
    print(f"[ok] {label}", flush=True)


def rows(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)    # read-only, so closing never checkpoints a snapshot
    try:
        return conn.execute("select id, v from t order by id").fetchall()
    finally:
        conn.close()


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ppc-switch-selftest-"))
    root, logs, state = tmp / "root", tmp / "log", tmp / "state"
    for d in (root, logs, state):
        d.mkdir()
    try:
        scenarios(tmp, root, logs, state)
    except AssertionError as exc:
        print(exc, flush=True)
        return 1
    finally:
        for pattern in (r"poolsvc-sup\.sh$", r"delta-svc\.sh$", r"fakeunit\.py (py|go) ", CHILD, STUBBORN):
            subprocess.run(["pkill", "-9", "-f", "--", pattern], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def scenarios(tmp, root, logs, state):
    unit = f"{PY} {FAKE}"
    delta = tmp / "delta-svc.sh"
    delta.write_text("#!/bin/bash\n"
                     f"while :; do {unit} py delta {PORTS['delta']} --exit-after \"$(cat {tmp}/round-delta)\"; "
                     f"sleep \"$(cat {tmp}/sleep-delta)\"; done\n")
    delta.chmod(0o755)
    (tmp / "round-delta").write_text("3")
    (tmp / "sleep-delta").write_text("1")

    def match(name, kind):
        return {"py" if kind == "py" else "go": rf"fakeunit\.py {kind} {name} [0-9]+",
                kind + "_exe": PY_EXE, kind + "_has": name}

    def role(name, **extra):
        port = PORTS[name]
        go = {"loop": [PY, str(FAKE), "go", name, str(port)], "every": 1} if name == "beta" else \
            {**match(name, "go"), "cmd": [PY, str(FAKE), "go", name, str(port)]}
        return {**match(name, "py"), **go, "health": f"http://127.0.0.1:{port}/health", "ports": [port],
                "grace": 4, "grace_py": 12, "probe": "http", "probe_url": f"http://127.0.0.1:{port}/probe",
                "term": 2, "env": {"FAKE_FLAGS": str(tmp)}, **extra}

    db, cfg = state / "alpha.sqlite", state / "alpha.json"
    conn = sqlite3.connect(db)
    conn.executescript("create table t(id integer primary key, v text);\n"
                       + "".join(f"insert into t values ({i}, '{v}');\n" for i, v in ROWS))
    # The upper-case rows sit only in the wal: keeper holds a read transaction, so no close ever checkpoints it.
    keeper = sqlite3.connect(db, isolation_level=None)
    keeper.execute("pragma journal_mode=wal")
    keeper.execute("update t set v = upper(v)")
    keeper.execute("begin")
    keeper.execute("select count(*) from t").fetchone()
    cfg.write_text(CFG)
    os.chmod(cfg, 0o600)
    roles_file = tmp / "roles.json"
    roles_file.write_text(json.dumps({
        "alpha": role("alpha", state=[str(db), str(cfg)]),
        "beta": role("beta"),
        "gamma": role("gamma"),
        "delta": {**role("delta", drain=True, drain_wait=12), "py": r"delta-svc\.sh$", "py_exe": r"^bash$", "py_has": "delta-svc.sh"},
    }))
    sup = tmp / "poolsvc-sup.sh"
    def ensure(name, extra=""):
        return f"ensure {name} '{match(name, 'py')['py']}' {unit} py {name} {PORTS[name]}{extra}"

    lines = [ensure("alpha", " --child"), ensure("beta"), ensure("gamma", " --ignore-term"),
             f"ensure delta 'delta-svc\\.sh$' {delta}",
             f"ensure plain 'fakeunit\\.py py plain {PORTS['plain']}' {unit} py plain {PORTS['plain']}"]
    src = SUP_SRC.read_text()
    a, b = src.index("# --- units begin ---\n"), src.index("# --- units end ---\n")
    # A fast loop, so restarts and lease expiry show up in seconds instead of minutes.
    sup.write_text(src[:a] + "# --- units begin ---\npass() {\n" + "".join(f"  {l}\n" for l in lines)
                   + "}\n" + src[b:].replace("sleep 60; done", "sleep 2; done"))
    sup.chmod(0o755)
    env = {**os.environ, "PPC_SWITCH_ROOT": str(root), "PPC_SWITCH_LOGDIR": str(logs), "PPC_SWITCH_SUP": str(sup),
           "PPC_SWITCH_ROLES": str(roles_file), "PPC_SWITCH_BIN": str(TOOL), "POOL_LOGDIR": str(logs)}

    def sw(*args, expect=0):
        p = subprocess.run([PY, str(TOOL), *args], env=env, capture_output=True, text=True, timeout=240)
        if p.returncode != expect:
            raise AssertionError(f"ppc-switch {' '.join(args)}: exit {p.returncode}, expected {expect}\n{p.stdout}{p.stderr}")
        return p.stdout + p.stderr

    def sup_log():
        return (logs / "supervisor.log").read_text()

    def on(name, kind):
        code, body = get(PORTS[name])
        return code == 200 and body.get("unit") == kind

    def touch(name):
        (tmp / name).write_text("")

    with open(logs / "supervisor.log", "ab") as fh:
        subprocess.Popen([str(sup)], stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                         start_new_session=True)
    for name in PORTS:
        wait_for(lambda: get(PORTS[name])[0] == 200, what=f"{name} up")
    plain_pid = get(PORTS["plain"])[1]["pid"]
    check("supervisor loop starts all five units", all(get(p)[0] == 200 for p in PORTS.values()))
    plan = {line.split()[0]: line.split()[1] for line in sw("plan").splitlines()[1:]}
    check("plan lists every role on Python", plan == {n: "py" for n in ("alpha", "beta", "gamma", "delta")}, sw("plan"))

    print("-- to-go")
    sw("to-go", "alpha", "--lease", "120")
    check("alpha answers as go after to-go", wait_for(lambda: on("alpha", "go"), what="alpha on go"))
    check("python alpha gone", not running(r"fakeunit\.py py alpha"))
    check("python alpha child reaped", wait_for(lambda: not running(CHILD), what="child reaped"))
    mode = (root / "mode" / "alpha").read_text().splitlines()
    check("mode file says go with a lease", mode[0] == "go" and mode[1].startswith("lease="), str(mode))
    snap = sorted((root / "snap" / "alpha").iterdir())[-1]
    wal = (snap / "alpha.sqlite-wal").stat().st_size
    check("snapshot holds the sqlite rows and the wal they live in", wal > 0 and rows(snap / "alpha.sqlite") == WAL_ROWS)
    check("snapshot holds the json", (snap / "alpha.json").read_text() == CFG)
    check("event logged", '"action": "to-go"' in (root / "events.jsonl").read_text())
    check("plain unit untouched", get(PORTS["plain"])[1]["pid"] == plain_pid)
    sw("to-go", "alpha", expect=1)
    check("second to-go refused, Go still serves", on("alpha", "go"))

    print("-- supervisor keeps the Go unit alive")
    go_pid = get(PORTS["alpha"])[1]["pid"]
    os.kill(go_pid, signal.SIGKILL)
    wait_for(lambda: on("alpha", "go") and get(PORTS["alpha"])[1]["pid"] != go_pid, what="go unit restarted")
    check("supervisor restarted the Go unit", on("alpha", "go") and get(PORTS["alpha"])[1]["pid"] != go_pid)
    check("python alpha still gone", not running(r"fakeunit\.py py alpha"))
    check("restart went to the go log", "restart alpha-go" in sup_log() and (logs / "alpha-go.log").exists())

    print("-- to-py --restore")
    cfg.unlink()
    cfg.write_text('{"who": "go"}\n')
    conn = sqlite3.connect(db)
    conn.execute("update t set v = 'go'")
    conn.commit()
    conn.close()
    sw("to-py", "alpha", "--restore")
    check("alpha answers as py after to-py", wait_for(lambda: on("alpha", "py"), what="alpha on py"))
    check("go alpha gone", not running(r"fakeunit\.py go alpha"))
    check("mode file removed", not (root / "mode" / "alpha").exists())
    check("state restored from the snapshot", cfg.read_text() == CFG and rows(db) == WAL_ROWS)
    check("a recreated state file comes back with its owner and mode",
          os.stat(cfg).st_uid == os.getuid() and os.stat(cfg).st_mode & 0o777 == 0o600, oct(os.stat(cfg).st_mode))

    print("-- lease expiry")
    sw("to-go", "beta", "--lease", "2")
    check("beta on go first", wait_for(lambda: on("beta", "go"), what="beta on go"))
    wait_for(lambda: on("beta", "py") and not (root / "mode" / "beta").exists(), timeout=40, what="beta lease rollback")
    check("expired lease rolled beta back to Python", on("beta", "py") and not running(r"fakeunit\.py go beta"))
    check("supervisor said so", "lease expired: beta" in sup_log(), sup_log()[-300:])

    # The supervisor's own to-py hook must give up on a role another switch is working on, not block the loop.
    with open(root / "alpha.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        t0 = time.time()
        out = sw("to-py", "alpha", "--no-pass", "--lock-wait", "2", expect=1)
        took = time.time() - t0
    check("--lock-wait gives up instead of blocking", took < 6 and "another switch is running" in out, out[-200:])

    print("-- hold")
    (root / "mode" / "gamma").write_text(f"hold\nlease={int(time.time()) + 600}\n")
    os.kill(get(PORTS["gamma"])[1]["pid"], signal.SIGKILL)
    subprocess.run([str(sup), "--once"], env=env, capture_output=True)
    time.sleep(3)
    check("a held role is started by nobody", get(PORTS["gamma"])[0] == 0)
    (root / "mode" / "gamma").unlink()
    subprocess.run([str(sup), "--once"], env=env, capture_output=True)
    check("released hold, supervisor starts Python again", wait_for(lambda: on("gamma", "py"), what="gamma back"))

    print("-- failed to-go rolls back by itself")
    gamma_pid = get(PORTS["gamma"])[1]["pid"]
    touch("fail-go-gamma")
    t0 = time.time()
    out = sw("to-go", "gamma", expect=1)
    check("to-go reports the rollback", "back on Python" in out, out)
    check("python that ignores TERM was killed after its grace",
          wait_for(lambda: on("gamma", "py"), what="gamma on py") and get(PORTS["gamma"])[1]["pid"] != gamma_pid
          and time.time() - t0 >= 2, f"{time.time() - t0:.1f}s")
    check("no mode file left behind", not (root / "mode" / "gamma").exists())
    (tmp / "fail-go-gamma").unlink()
    touch("fail-health-gamma")
    out = sw("to-go", "gamma", expect=1)
    check("a Go unit failing health rolls back", "back on Python" in out and "http 500" in out, out)
    check("gamma back on Python again", wait_for(lambda: on("gamma", "py"), what="gamma on py"))
    (tmp / "fail-health-gamma").unlink()

    print("-- rollback under a running supervisor")
    touch("stubborn-go-gamma")
    sw("to-go", "gamma")
    check("gamma on go, its child ignores TERM", wait_for(lambda: on("gamma", "go"), what="gamma on go") and running(STUBBORN))
    restarts = sup_log().count("restart gamma-go")
    sw("to-py", "gamma")
    check("supervisor started no second Go unit on the way out", sup_log().count("restart gamma-go") == restarts, sup_log()[-300:])
    check("gamma back on Python, child reaped",
          on("gamma", "py") and not running(r"fakeunit\.py go gamma") and wait_for(lambda: not running(STUBBORN), what="child reaped"))
    (tmp / "stubborn-go-gamma").unlink()

    print("-- draining loop role")
    sw("to-go", "delta")
    check("delta on go after its round finished", wait_for(lambda: on("delta", "go"), what="delta on go"))
    check("python delta and its loop gone", not running(r"fakeunit\.py py delta") and not running(r"delta-svc\.sh$"))
    sw("to-py", "delta")
    check("delta back on Python", wait_for(lambda: on("delta", "py"), what="delta on py"))
    (tmp / "sleep-delta").write_text("60")
    wait_for(lambda: running(r"^sleep 60$"), what="delta sleeping between rounds")
    t0 = time.time()
    sw("to-go", "delta")
    took = time.time() - t0
    check("a sleep between rounds does not hold the switch", on("delta", "go") and took < 10, f"{took:.1f}s")
    sw("to-py", "delta")
    check("delta back on Python after the short switch", wait_for(lambda: on("delta", "py"), what="delta on py"))
    (tmp / "sleep-delta").write_text("1")
    (tmp / "round-delta").write_text("60")
    wait_for(lambda: running(r"fakeunit\.py py delta [0-9]+ --exit-after 60$"), what="a long delta round")
    t0 = time.time()
    sw("to-go", "delta")
    took = time.time() - t0
    check("a round that will not finish is killed after drain_wait",
          on("delta", "go") and not running(r"fakeunit\.py py delta") and 12 <= took < 30, f"{took:.1f}s")
    sw("to-py", "delta")
    check("delta back on Python", wait_for(lambda: on("delta", "py"), what="delta on py"))
    (tmp / "round-delta").write_text("3")

    print("-- install: swap the supervisor, restart its loop once")
    old = running(r"poolsvc-sup\.sh$")
    sup2 = tmp / "sup2.sh"
    sup2.write_text(sup.read_text() + "# swapped by selftest\n")
    sw("install", "--supervisor", str(sup2), "--force")
    new = running(r"poolsvc-sup\.sh$")
    check("supervisor file swapped", sup.read_text() == sup2.read_text())
    check("exactly one loop, a new one", len(old) == 1 and len(new) == 1 and new != old, f"old {old} new {new}")
    check("one backup kept", len(list(tmp.glob("poolsvc-sup.sh.bak.*"))) == 1)

    print("-- trial")
    out = sw("trial", "--roles", "alpha,beta", "--minutes", "0.12", "--baseline", "0.05", "--interval", "1", "--id", "t1")
    summary = json.load(open(root / "trials" / "t1" / "summary.json"))
    check("trial ends ok for both roles", all(s["status"] == "ok" for s in summary["detail"].values()), out)
    samples = [json.loads(s) for s in (root / "trials" / "t1" / "samples.jsonl").read_text().splitlines()]
    go = [s for s in samples if s["unit"] == "go"]
    check("samples recorded with health and rss", len(go) >= 10 and all(s["health"] == 200 and s["rss_kb"] > 0 for s in go),
          f"{len(go)} go samples")
    check("everything back on Python, no mode file left",
          all(on(n, "py") for n in PORTS) and not any((root / "mode").iterdir()), sw("plan"))
    check("plain unit never restarted", get(PORTS["plain"])[1]["pid"] == plain_pid)

    print("-- trial rolls a role back when it breaks")
    touch("fail-probe-alpha")
    out = sw("trial", "--roles", "alpha", "--minutes", "0.3", "--interval", "1", "--id", "t2", expect=1)
    d = json.load(open(root / "trials" / "t2" / "summary.json"))["detail"]["alpha"]
    check("failing probe rolls alpha back", d["status"] == "rolled-back" and "probe failing 3x" in d["fail"], out)
    check("alpha on Python again", on("alpha", "py"))
    (tmp / "fail-probe-alpha").unlink()
    touch("crash-go-alpha")
    out = sw("trial", "--roles", "alpha", "--minutes", "0.5", "--interval", "1", "--id", "t3", expect=1)
    d = json.load(open(root / "trials" / "t3" / "summary.json"))["detail"]["alpha"]
    check("a crashing Go unit is a rollback",
          d["status"] == "rolled-back" and d["restarts"] >= 1 and ("crash loop" in d["fail"] or "not running" in d["fail"]), out)
    check("alpha on Python again", on("alpha", "py"))
    (tmp / "crash-go-alpha").unlink()

    print("-- roles outside the table")
    sw("pattern", "go", "plain", expect=1)
    check("no Go pattern for a role ppc-switch does not own", True)
    check("plain unit never restarted", get(PORTS["plain"])[1]["pid"] == plain_pid)

    print("-- a role that finished no round is not ok")
    data = json.loads(roles_file.read_text())
    data["gamma"].update(probe="gen", marker=str(tmp / "marker"))
    roles_file.write_text(json.dumps(data))
    touch("marker")
    out = sw("trial", "--roles", "gamma", "--minutes", "0.1", "--interval", "1", "--id", "t4", expect=1)
    d = json.load(open(root / "trials" / "t4" / "summary.json"))["detail"]["gamma"]
    check("no round on Go reads unproven, not ok", d["status"] == "unproven" and "no round completed" in d["fail"], out)
    check("gamma back on Python", on("gamma", "py"))


if __name__ == "__main__":
    sys.exit(main())
