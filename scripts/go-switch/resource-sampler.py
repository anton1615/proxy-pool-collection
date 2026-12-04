#!/usr/bin/env python3
"""Read-only /proc sampler: per-group CPU, RAM and disk IO with checkpoints.

usage: python3 sampler2.py <seconds> [dt_s] [checkpoint_seconds_csv] [top_n]
Prints one block per checkpoint (deltas since the previous checkpoint) and a
FINAL block (cumulative over the whole window, plus lifetime-average CPU).
"""
import os
import re
import sys
import time

WIN = int(sys.argv[1]) if len(sys.argv) > 1 else 180
DT = float(sys.argv[2]) if len(sys.argv) > 2 else 1.0
CK = [int(x) for x in sys.argv[3].split(",")] if len(sys.argv) > 3 and sys.argv[3] else []
TOP = int(sys.argv[4]) if len(sys.argv) > 4 else 8
HZ = os.sysconf("SC_CLK_TCK")
NCPU = os.cpu_count() or 1
TAGGED = ("urnproxy", "curl", "openvpn")
NAMED = ("urnproxy", "mihomo", "curl", "openvpn", "Xvfb", "node", "hermes", "omp", "tailscaled",
         "containerd", "docker", "cloakbrowser", "sing-box", "xray", "ffmpeg", "ffplay")


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def mask(cmd):
    out, hide = [], False
    for t in cmd.split():
        if hide:
            out.append("<x>")
            hide = False
        elif t.startswith("-") and re.search(r"token|pass|secret|key|auth|psk", t, re.I):
            out.append(t)
            hide = True
        elif re.fullmatch(r"[A-Za-z0-9_\-\.=]{28,}", t):
            out.append("<x>")
        else:
            out.append(t)
    return " ".join(out)


def proc_stat(pid):
    s = read(f"/proc/{pid}/stat")
    if not s:
        return None
    try:
        f = s[s.rindex(b")") + 2:].split()
        return int(f[1]), int(f[11]) + int(f[12]), int(f[19])   # ppid, utime+stime, starttime
    except (ValueError, IndexError):
        return None


def base_group(comm, cmd):
    toks = cmd.split()
    low = cmd.lower()
    exe = os.path.basename(toks[0]) if toks else comm
    if exe == "ppc" or comm == "ppc":
        return "go:" + (toks[1] if len(toks) > 1 and not toks[1].startswith("-") else "?")
    if "python" in low or comm.startswith("python"):
        for tok in toks:
            if tok.endswith(".py"):
                return "py:" + os.path.basename(tok)
        if "foxyvpn" in low:
            return "foxyvpn-backend"
        return "py:" + (toks[toks.index("-m") + 1] if "-m" in toks else "other")
    if comm.startswith("chrome") or "chromium" in low:
        return "chrome"
    for name in NAMED:
        if comm == name or exe == name or low.startswith(name + " ") or ("/" + name + " ") in low:
            if name == "mihomo":
                for flag in ("-d", "-f"):
                    if flag in toks and toks.index(flag) + 1 < len(toks):
                        p = toks[toks.index(flag) + 1].rstrip("/")
                        return "mihomo[" + "/".join(p.split("/")[-2:]) + "]"
                return "mihomo[?]"
            if name == "node":
                for tok in toks[1:]:
                    if tok.startswith("--"):
                        break
                    if not tok.startswith("-"):
                        return "node:" + os.path.basename(tok.rstrip("/"))[:24]
            return name
    if comm.startswith("kworker") or comm.startswith("ksoftirq"):
        return "k:" + comm.split("/")[0]
    return comm[:20] or "other"


def io_of(pid):
    rch = wch = rb = wb = 0
    for line in read(f"/proc/{pid}/io").decode("utf-8", "replace").splitlines():
        p = line.split()
        if len(p) != 2:
            continue
        k, v = p[0], int(p[1])
        if k == "rchar:":
            rch = v
        elif k == "wchar:":
            wch = v
        elif k == "read_bytes:":
            rb = v
        elif k == "write_bytes:":
            wb = v
    return rch + wch, rb, wb


def status_of(pid):
    rss = anon = thr = 0
    for line in read(f"/proc/{pid}/status").decode("utf-8", "replace").splitlines():
        if line.startswith("VmRSS:"):
            rss = int(line.split()[1])
        elif line.startswith("RssAnon:"):
            anon = int(line.split()[1])
        elif line.startswith("Threads:"):
            thr = int(line.split()[1])
    return rss, anon, thr


def pss_of(pid):
    s = read(f"/proc/{pid}/smaps_rollup").decode("utf-8", "replace")
    for line in s.splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1]), True
    return 0, False


def cg_root():
    """Container (root cgroup) CPU and memory split, when the files exist."""
    m = re.search(r"usage_usec (\d+)", read("/sys/fs/cgroup/cpu.stat").decode())
    cur = read("/sys/fs/cgroup/memory.current").decode().strip()
    st = {}
    for line in read("/sys/fs/cgroup/memory.stat").decode().splitlines()[:80]:
        k, _, v = line.partition(" ")
        if v.isdigit():
            st[k] = int(v)
    return int(m.group(1)) if m else 0, int(cur) if cur.isdigit() else 0, st


def host():
    v = [int(x) for x in read("/proc/stat").decode().splitlines()[0].split()[1:]]
    disks = {}
    for line in read("/proc/diskstats").decode().splitlines():
        p = line.split()
        if len(p) < 14 or not p[2].startswith(("vd", "sd", "nvme", "nbd", "xvd", "dm-")):
            continue
        disks[p[2]] = (int(p[5]), int(p[9]), int(p[11]), int(p[12]))  # rd sectors, wr sectors, inflight, io_ms
    vm = {}
    for line in read("/proc/vmstat").decode().splitlines():
        k, _, val = line.partition(" ")
        if k in ("pgpgin", "pgpgout", "pgmajfault", "pswpin", "pswpout"):
            vm[k] = int(val)
    return {"t": time.time(), "total": sum(v), "raw": v, "disks": disks, "vm": vm,
            "la": read("/proc/loadavg").decode().split()[:3], "cg": cg_root()}


def meminfo():
    out = {}
    for line in read("/proc/meminfo").decode().splitlines():
        k, _, v = line.partition(":")
        if k in ("MemTotal", "MemAvailable", "MemFree", "Buffers", "Cached", "Shmem", "Dirty", "Writeback",
                 "SwapTotal", "SwapFree", "Slab"):
            out[k] = int(v.split()[0]) // 1024
    return out


def psi():
    out = []
    for f in ("cpu", "memory", "io"):
        vals, cur = {}, None
        for x in read(f"/proc/pressure/{f}").decode().split():
            if "=" in x and cur:
                vals[f"{cur}.{x.split('=')[0]}"] = x.split("=")[1]
            else:
                cur = x
        out.append(f"{f} some(avg10/60/300)={vals.get('some.avg10')}/{vals.get('some.avg60')}/{vals.get('some.avg300')}"
                   f" full={vals.get('full.avg10', '0')}/{vals.get('full.avg60', '0')}/{vals.get('full.avg300', '0')}")
    return " | ".join(out)


def cg_snapshot():
    out = {}
    base = "/sys/fs/cgroup"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    for name in names:
        d = os.path.join(base, name)
        u = read(d + "/cpu.stat").decode()
        m = re.search(r"usage_usec (\d+)", u)
        mem = read(d + "/memory.current").decode().strip()
        if not m or not mem.isdigit():
            continue
        st = read(d + "/memory.stat").decode()
        anon = re.search(r"^anon (\d+)", st, re.M)
        out[name] = (int(m.group(1)), int(mem), int(anon.group(1)) if anon else 0)
    return out


def new():
    return {"cpu": 0, "sysio": 0, "rb": 0, "wb": 0, "rss": 0, "rss_max": 0, "anon": 0, "thr": 0,
            "pss": 0, "pss_n": 0, "n": 0}


cum, prevck = {}, {}
prev = {}      # pid -> [ticks, sysio, rb, wb, group, start]
pgroup = {}    # pid -> group
pinfo = {}     # pid -> "comm[cmd]"
prss = {}      # pid -> rss kB (latest)
wcpu, wwb = {}, {}
cg_last = cg_snapshot()
born = {"n": 0, "cpu": 0}


def bump(g):
    return cum.setdefault(g, new())


def checkpoint(kind, t0, h_last):
    h_now = host()
    wall = h_now["t"] - h_last["t"]
    dtot = max(h_now["total"] - h_last["total"], 1)

    def pct(i):
        return 100.0 * (h_now["raw"][i] - h_last["raw"][i]) / dtot

    busy = 100 - pct(3) - pct(4)
    print(f"\n== {kind} t={h_now['t'] - t0:.0f}s window={wall:.0f}s busy={busy / 100 * NCPU:.2f}/{NCPU} cores "
          f"load={' '.join(h_now['la'])}", flush=True)
    print(f"cpu%: user={pct(0):.1f} nice={pct(1):.1f} sys={pct(2):.1f} iowait={pct(4):.1f} irq={pct(5):.1f} "
          f"softirq={pct(6):.1f} steal={pct(7):.1f} idle={pct(3):.1f}")
    print("psi:", psi())
    print("mem_MB:", " ".join(f"{k}={v}" for k, v in meminfo().items()))
    dl, dev_wr = [], 0.0
    for name, (r, w, infl, ms) in h_now["disks"].items():
        p = h_last["disks"].get(name, (r, w, infl, ms))
        dr, dw, dm = (r - p[0]) * 512 / 1e6, (w - p[1]) * 512 / 1e6, ms - p[3]
        dev_wr += dw
        if dr + dw > 0.5 or infl:
            dl.append(f"{name} rd={dr:.1f}MB({dr / wall:.2f}MB/s) wr={dw:.1f}MB({dw / wall:.2f}MB/s) "
                      f"util={100 * dm / 1000 / wall:.1f}% inflight_now={infl}")
    print("disk:", " ; ".join(dl) or "no block device traffic")
    vm, pvm = h_now["vm"], h_last["vm"]
    print("vmstat(+KB):", " ".join(f"{k}={vm.get(k, 0) - pvm.get(k, 0)}" for k in ("pgpgin", "pgpgout", "pgmajfault", "pswpin", "pswpout")))
    du = h_now["cg"][0] - h_last["cg"][0]
    cur, st = h_now["cg"][1], h_now["cg"][2]
    print(f"cgroup(root): cpu={du / 1e6 / wall:.2f} cores (all visible tasks) | mem_cur={cur / 1048576:.0f}MB "
          + " ".join(f"{k}={st.get(k, 0) / 1048576:.0f}MB" for k in ("anon", "file", "kernel", "slab", "shmem", "pagetables", "sock")))
    print(f"procs: visible_now={len(prev)} born_in_window={born['n']} (cpu credited {born['cpu'] / HZ:.1f}s)")

    rows, sum_cpu, sum_rb, sum_wb = [], 0.0, 0.0, 0.0
    for g in sorted(set(cum) | set(prevck)):
        c, p = cum.get(g, new()), prevck.get(g, new())
        cpu_s = (c["cpu"] - p["cpu"]) / HZ
        rb, wb, sysio = (c["rb"] - p["rb"]) / 1e6, (c["wb"] - p["wb"]) / 1e6, (c["sysio"] - p["sysio"]) / 1e6
        sum_cpu, sum_rb, sum_wb = sum_cpu + cpu_s, sum_rb + rb, sum_wb + wb
        rows.append([g, cpu_s, rb, wb, sysio, c])
    rows.sort(key=lambda r: -r[1])
    print(f"-- CPU by group (window avg, % of one core) | groups={100 * sum_cpu / wall:.1f}%core "
          f"host={busy * NCPU:.1f}%core unattributed={(busy * NCPU - 100 * sum_cpu / wall):.1f}%core")
    for g, cpu_s, rb, wb, sysio, c in [r for r in rows if r[1] / wall > 0.0005][:TOP + 4]:
        print(f"{g} | {100 * cpu_s / wall:.2f}% | {cpu_s:.1f}s | procs={c['n']}")
    ram = sorted(((c["rss"], g, c) for g, c in cum.items() if c["rss"] > 0), key=lambda x: -x[0])
    print(f"-- RAM by group (MB; rss sums shared libs per process, anon = private) | "
          f"sum_rss={sum(r for r, _, _ in ram) / 1024:.0f} sum_anon={sum(c['anon'] for _, _, c in ram) / 1024:.0f}")
    for r, g, c in ram[:TOP + 4]:
        kindp = "pss" if c["pss_n"] >= c["n"] else "est"
        print(f"{g} | rss={r / 1024:.0f} | peak={c['rss_max'] / 1024:.0f} | anon={c['anon'] / 1024:.0f} | "
              f"{kindp}={c['pss'] / 1024:.0f} | procs={c['n']} thr={c['thr']}")
    print(f"-- disk IO by group (real block bytes) | groups rd={sum_rb:.1f}MB wr={sum_wb:.1f}MB "
          f"device wr={dev_wr:.1f}MB unattributed={dev_wr - sum_wb:.1f}MB")
    for g, cpu_s, rb, wb, sysio, c in [r for r in sorted(rows, key=lambda r: -(r[2] + r[3])) if r[2] + r[3] > 0.05][:TOP]:
        print(f"{g} | rd={rb:.1f}MB | wr={wb:.1f}MB | sysio={sysio:.0f}MB")
    if kind == "FINAL":
        life, up = {}, float(read("/proc/uptime").decode().split()[0])
        for pid, rec in prev.items():
            st = proc_stat(pid)
            if not st:
                continue
            age = up - st[2] / HZ
            if age <= 0:
                continue
            l = life.setdefault(rec[4], [0.0, 0.0])
            l[0] += st[1] / HZ
            l[1] += age
        ls = [(g, a, b) for g, (a, b) in life.items() if a > 0.5]
        ls.sort(key=lambda x: -x[1] / x[2])
        print("-- lifetime avg CPU (% of one core since process start):",
              " ; ".join(f"{g}={100 * a / b:.2f}%({a:.0f}s/{b:.0f}s)" for g, a, b in ls[:TOP + 4]))
    else:
        def ptop(d, n, f):
            return [(pid, v) for pid, v in sorted(d.items(), key=lambda kv: -kv[1])[:n] if v > 0]
        print("-- top procs CPU:", " ; ".join(f"{pid}:{pinfo.get(pid, '?')[:46]}={100 * v / HZ / wall:.1f}%" for pid, v in ptop(wcpu, 6, 1)))
        print("-- top procs write:", " ; ".join(f"{pid}:{pinfo.get(pid, '?')[:46]}={v / 1e6:.1f}MB" for pid, v in ptop(wwb, 6, 1) if v > 2e4))
        print("-- top procs RSS:", " ; ".join(f"{pid}:{pinfo.get(pid, '?')[:40]}={v / 1024:.0f}MB" for pid, v in sorted(prss.items(), key=lambda kv: -kv[1])[:10]))
    cg_now = cg_snapshot()
    cg = []
    for name, (u, mem, anon) in cg_now.items():
        p = cg_last.get(name)
        if p:
            cg.append((100 * (u - p[0]) / 1e6 / wall, name, mem / 1048576, anon / 1048576))
    print("-- cgroups by CPU (%core, since prev; mem_cur MB / anon MB):",
          " ; ".join(f"{n}={c:.2f}%/{m:.0f}/{a:.0f}" for c, n, m, a in sorted(cg, key=lambda x: -x[0]) if c > 0.05) or "n/a")
    print("-- cgroups by mem_cur:", " ; ".join(f"{n}={m:.0f}/{a:.0f}" for c, n, m, a in sorted(cg, key=lambda x: -x[2])[:12] if m > 20))
    return h_now, cg_now


t0 = time.time()
h_last = host()
scan_i = ck_i = 0
first = True
while True:
    now = time.time()
    el = now - t0
    if scan_i and ((ck_i < len(CK) and el >= CK[ck_i]) or el >= WIN):
        final = el >= WIN
        h_last, cg_last = checkpoint("FINAL" if final else f"checkpoint #{ck_i + 1}", t0, h_last)
        prevck = {g: dict(c) for g, c in cum.items()}
        wcpu, wwb = {}, {}
        born = {"n": 0, "cpu": 0}
        ck_i += 1
        if final:
            print("SAMPLER DONE", flush=True)
            break
    if el >= WIN:
        break
    scan_i += 1
    pids = [p for p in os.listdir("/proc") if p.isdigit()]
    for pid in pids:
        st = proc_stat(pid)
        if st is None:
            continue
        ppid, ticks, start = st
        rec = prev.get(pid)
        if rec is not None and rec[5] != start:
            rec = None
        if rec is None:
            comm = read(f"/proc/{pid}/comm").decode("utf-8", "replace").strip()
            cmd = read(f"/proc/{pid}/cmdline").replace(b"\0", b" ").decode("utf-8", "replace").strip()
            g = base_group(comm, cmd or comm)
            parent = pgroup.get(ppid)
            if g in TAGGED and parent is None and os.path.exists(f"/proc/{ppid}"):
                parent = base_group(read(f"/proc/{ppid}/comm").decode("utf-8", "replace").strip(),
                                    read(f"/proc/{ppid}/cmdline").replace(b"\0", b" ").decode("utf-8", "replace").strip() or "x")
                pgroup[ppid] = parent
            if g in TAGGED and parent and parent != g and not parent.startswith("k:"):
                g = f"{g}<{parent}>"
            pgroup[pid] = g
            pinfo[pid] = f"{comm}[{mask(cmd)[:90]}]"
        else:
            g = rec[4]
        sysio, rb, wb = io_of(pid)
        if rec is None:
            if not first:  # born inside the previous interval: count its whole life so far
                d = bump(g)
                d["cpu"], d["sysio"], d["rb"], d["wb"] = d["cpu"] + ticks, d["sysio"] + sysio, d["rb"] + rb, d["wb"] + wb
                wcpu[pid], wwb[pid] = ticks, wb
                born["n"], born["cpu"] = born["n"] + 1, born["cpu"] + ticks
        else:
            d = bump(g)
            dt = max(ticks - rec[0], 0)
            d["cpu"] += dt
            d["sysio"] += max(sysio - rec[1], 0)
            d["rb"] += max(rb - rec[2], 0)
            d["wb"] += max(wb - rec[3], 0)
            if dt:
                wcpu[pid] = wcpu.get(pid, 0) + dt
            if wb > rec[3]:
                wwb[pid] = wwb.get(pid, 0) + wb - rec[3]
        prev[pid] = [ticks, sysio, rb, wb, g, start]
    for pid in list(prev):
        if pid not in pids:
            del prev[pid]
            pgroup.pop(pid, None)
            prss.pop(pid, None)
    if not first and scan_i % 10 == 0:
        grp = {}
        for pid, rec in prev.items():
            r, anon, thr = status_of(pid)
            prss[pid] = r
            x = grp.setdefault(rec[4], [0, 0, 0, 0])
            x[0] += r
            x[1] += anon
            x[2] += thr
            x[3] += 1
        with_pss = scan_i % 30 == 0
        for g, (r, anon, thr, n) in grp.items():
            d = bump(g)
            d["rss"], d["anon"], d["thr"], d["n"] = r, anon, thr, n
            d["rss_max"] = max(d["rss_max"], r)
            if with_pss:
                pss = real = 0
                for pid, rec in prev.items():
                    if rec[4] != g:
                        continue
                    p, ok = pss_of(pid)
                    if not ok:
                        a = status_of(pid)
                        p = a[0] and a[1] + (a[0] - a[1])  # RssAnon + RssFile as the fallback
                    pss += p
                    real += ok
                d["pss"], d["pss_n"] = pss, real
    first = False
    time.sleep(DT)
