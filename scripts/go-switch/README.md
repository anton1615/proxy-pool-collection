# go-switch: run a pool role on the Go `ppc` binary, measure, switch back

Moves one proxy pool role at a time from its Python unit to the Go `ppc` unit
on the same ports and state, keeps the supervisor watching it, and switches it
back on the first sign of trouble. Nothing here edits a Python unit: a role on
Go is a mode file plus a running `ppc` process.

| File | What it is |
| --- | --- |
| `poolsvc-sup.sh` | The host supervisor with a mode branch: a held role is left to `ppc-switch`, a `go` role gets its Go unit restarted like any other, and an expired lease rolls the role back. |
| `ppc-switch` | The switch and trial tool (Python 3 standard library only, runs as root). |
| `selftest.py`, `fakeunit.py` | Local end-to-end test with fake units: `python3 scripts/go-switch/selftest.py`. |

## How a role is switched

`ppc-switch to-go ROLE`:

1. Writes `hold` with a lease, so the supervisor starts nothing for the role.
2. Stops the Python unit and the children it leaves behind. A role that loops
   around one round (the hubs) waits for the round in flight to finish first.
3. Snapshots the role's state files to `/var/lib/poolsvc/snap/ROLE/`.
4. Starts the Go unit, waits for its health endpoint, then publishes `go`.

Any failed step rolls the role back to Python before returning non-zero.

`ppc-switch to-py ROLE [--restore]` holds the role, stops the Go unit, drops
the mode file, and runs one supervisor pass, which restarts the Python unit.
`--restore` also puts the newest snapshot back.

A role on `go` is tied to a **lease**. `trial` renews its leases while it runs;
if the trial process dies, the supervisor rolls every leased role back within
ten minutes. `to-go ROLE --lease 0` switches without a lease.

## Commands

```sh
ppc-switch plan                      # every role: mode, Python pid, Go pid, health
ppc-switch precheck                  # what to-go needs; switches nothing
ppc-switch trial --roles A,B --minutes 60 --baseline 5 --id name
                                     # measure Python 5 min, switch, watch 60 min, switch back, report
ppc-switch to-go ROLE [--lease N]    # N seconds before the supervisor reverts it (default 3600)
ppc-switch to-py ROLE|all [--restore]
ppc-switch install --ppc ppc.gz --sha SHA256 --supervisor poolsvc-sup.sh
```

Roles: `webui`, `shared-mihomo-reg`, `shared-mihomo-gen`, `vpngate-hub`,
`vpngate-speed`, `urn-hub`, `urn-speed`, `windscribe`, `urn-pool`, `ipp`,
`adguard-pool`.

## What a trial watches

Every 30 seconds it samples the unit and its process tree (alive, restarts,
RSS, CPU, health). Every 60 seconds it runs a functional probe: a request
through a live client port for the pools, `socks5h` to Cloudflare trace; the
proxied routes for the webui; a finished round for the hubs and the provider; a
growing log for the speed daemons.

It rolls a role back on a panic in the Go log, three restarts, two samples not
running, three failing health samples, three failing port or webui probes, no
finished round in time, or a speed daemon log silent for ten minutes. A probe
that already fails on Python during the baseline never triggers a rollback for
that role; it is reported instead.

A role still on Go when the window ends reads `ok`, or `unproven` when it
finished no round (hubs, provider) or its log never grew (speed daemons).
`unproven` ends the trial non-zero.

The report prints at the end and is saved to
`/var/lib/poolsvc/trials/ID/summary.json` with the raw samples beside it.
Switches are logged to `/var/lib/poolsvc/events.jsonl`; each Go unit writes to
`/var/log/poolsvc/ROLE-go.log`.

## Install on the host

```sh
install -m 755 ppc-switch /usr/local/bin/ppc-switch
ppc-switch install --ppc ppc.gz --sha <sha256 of the unpacked binary> --supervisor poolsvc-sup.sh
ppc-switch precheck
```

`install` keeps the previous supervisor as `poolsvc-sup.sh.bak.<time>` and
restarts the supervisor loop once. Without a mode file the new supervisor
behaves exactly like the old one. To remove it: copy the backup back, kill the
supervisor loop, start it again, and run `ppc-switch to-py all` first.
