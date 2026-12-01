# 🦊 foxyvpn-pool

**One shared token pool, many clients.** `foxyvpn-pool` turns
[foxyvpn](https://pypi.org/project/foxyvpn/) — the Local SOCKS5 proxy client
for the Mozilla VPN / Firefox VPN proxy service — from a single-machine,
single-client tool into a small **multi-client service for your trusted
network**: every client gets its own dedicated Mozilla VPN exit behind a
stable port, delivered as 🧾 mihomo subscription nodes and controlled over a
⚙️ HTTP API.

> Unofficial community software. Not affiliated with or endorsed by Mozilla.
> Only use it with accounts and a subscription you are authorized to use, in
> accordance with Mozilla's terms of service.

## ✨ Highlights

- 🖥 **One pool, N clients** — every foxyvpn instance draws from the same
  pre-provisioned token pool on the host
- 🚪 **A stable port per client** — public ports come from a monotonic
  counter persisted in the state DB, so subscription URLs never go stale
- ♻️ **Dynamic quota refills** — remaining quota is polled from Guardian's
  `X-Quota-*` headers; an instance whose token set runs dry is moved to a
  fresh one **without dropping a single client connection**
- 🌍 **Region switching that nobody notices** — `GET /country?uid=…&country=JP`
  warms up a replacement instance first; the client's connections keep
  flowing while the old instance drains
- 🧾 mihomo subscription endpoint (`/sub?uid=…`) plus plain SOCKS5 for
  anything else
- ⚙️ Full instance lifecycle from the API: register, delete, list servers,
  switch upstream, status
- 🪝 Zero changes to foxyvpn itself — it is only ever started by the wrapper
  (the vendored `1.0.2` package stays byte-identical)

## 🤔 Why wrap foxyvpn?

Plain foxyvpn is a **local** client, by design:

| foxyvpn alone | foxyvpn-pool |
|---|---|
| One SOCKS5 listener, meant for the machine it runs on | Many clients across a trusted network, each with its own exit |
| One process = one client consuming its own token pool | One **shared** token pool, dynamically partitioned into per-instance sets as clients come and go |
| Switching country means restarting the listener — every client connection dies with it | A restart happens **behind** a byte-relay: new connections move to the new instance, existing ones finish on the old one, nobody notices |
| Quota refills are your problem | The wrapper watches the quota, refills token sets ahead of exhaustion, and puts spent accounts back in the pool |

The key trick that makes the invisible switch possible: SOCKS5 carries
exactly **one tunnel per TCP connection**, so every client connection is
independent; a swap only affects connections that arrive after it.

The front accepts **both SOCKS5 and HTTP proxy (`CONNECT`) clients** on the
same port, so a client that speaks HTTP proxy does not need its own
socks5→http converter. It sniffs the first byte, terminates that handshake
itself, and dials the inner SOCKS5 backend on the client's behalf; after the
handshake it only moves bytes.

## 🧠 How it works

```
client ──socks5h / HTTP CONNECT──> <bind-host>:2000x   🚪 front (terminates the handshake)
                                           │
              old instance keeps serving its connections ◄── 🔁 flip
                                           │                (drain, then retire)
                                   127.0.0.1:300xx    🦊 foxyvpn backend
                                           │
                              *.fastly-masque.net:2499 ──► 🌍 exit
```

Every client (a `uid` of its choosing) gets:

- a **public port** (`20000+`, bound to the network address, stable for its
  lifetime) served by a byte-relay, and
- an **internal** foxyvpn process (`127.0.0.1:30000+`) holding a private
  slice of the token pool (5 pool tokens by default).

Swapping — a new upstream for a country change, or a fresh token set after
quota refills — always follows the same choreography: start and warm up the
replacement → flip the relay → retire the old instance once the connections
it carries have drained.

## ♻️ The shared token pool

- `pool.txt` holds your pre-provisioned FxA session tokens, one per line.
  Each account must already have its Mozilla VPN entitlement activated —
  Guardian refuses (401/403) otherwise.
- Tokens are re-read every poll cycle, so appending to the file is enough —
  no restart needed.
- The wrapper probes Guardian for the remaining quota of every account
  (bounded to 6 concurrent; the access-token exchange is cached in memory)
  and moves an instance to a fresh set **before** its current one runs dry.
  Accounts with quota left return to the pool; empty ones are marked dead.
- If a backend dies on its own (foxyvpn exits when proxy-pass renewal fails
  for 120 s), it is replaced at once — same public port (see Recovery on exit).

## 🚀 Install

```bash
git clone https://github.com/anton1615/foxyvpn-pool.git ~/foxyvpn-pool
python3 -m venv ~/foxyvpn-pool/.venv
~/foxyvpn-pool/.venv/bin/pip install ~/foxyvpn-pool
```

Configure the token pool and state (kept outside the checkout):

```bash
mkdir -p ~/foxyvpn-data/auth
cp ~/foxyvpn-pool/wrapper/pool.txt.example ~/foxyvpn-data/pool.txt
#   ^ fill pool.txt with your pre-provisioned FxA session tokens
cp ~/foxyvpn-pool/wrapper/auth.example.json ~/foxyvpn-data/auth/user@example.org.json
#   ^ optional: uid/email/quota metadata for nicer logs and a warm quota table
```

A foreground test run:

```bash
~/foxyvpn-pool/.venv/bin/python ~/foxyvpn-pool/wrapper/wrapper.py \
    --pool ~/foxyvpn-data/pool.txt --auth-dir ~/foxyvpn-data/auth \
    --pool-dir ~/foxyvpn-data/pools --db ~/foxyvpn-data/db.sqlite
```

As a systemd --user service:

```bash
cp ~/foxyvpn-pool/wrapper/foxyvpn-pool.service.example \
   ~/.config/systemd/user/foxyvpn-pool.service
systemctl --user daemon-reload && systemctl --user enable --now foxyvpn-pool
journalctl --user -u foxyvpn-pool -f
```

By default the wrapper binds everything to this host's Tailscale address
(and waits for it to appear at boot). Override with `--bind-host`.

## 🖥️ Web UI

Set `--ui-token` and the dashboard appears at `/<token>/`. That prefix is an
alias, not a gate: every API path also answers under it (`/<token>/register`,
`/<token>/sub`, …), while the bare paths keep working unchanged, so existing
subscriptions and clients need no edit. There is no login; the token just
keeps the dashboard off the bare root.

```bash
~/foxyvpn-pool/.venv/bin/python ~/foxyvpn-pool/wrapper/wrapper.py \
    --ui-token "$(openssl rand -hex 12)"
```

The page lists every node with its name, public port, SOCKS5 URL, current
country/upstream, live connection count and proxy-pass expiry, and offers:

- ➕ create a node (optionally in a country),
- 🔁 switch a node's country — the public port never changes, existing
  connections drain in the background,
- 🗑 delete a node, behind a confirmation dialog.

It refreshes itself every 15 s. Without `--ui-token` nothing changes: the
API stays on the bare paths and the UI is disabled.

## ⚙️ HTTP API

Example host below: `[IP]` — replace with your own. With `--ui-token TOKEN`
every path in the table also answers under `/<TOKEN>` (`/status` and
`/<TOKEN>/status` are the same endpoint); the bare paths are unchanged.

| Endpoint | Meaning |
|---|---|
| `GET /register?uid=<name>` | 🚪 Reserve a client: allocates tokens, starts its instance, returns its stable port. Idempotent for the same name. Optional `&country=JP` or `&proxy=host:2499` |
| `GET /delete?uid=<name>` | 🗑 Tear the instance down, release tokens and port |
| `GET /sub?uid=<name>` | 🧾 mihomo YAML with that one node |
| `GET /sub` | 🧾 mihomo YAML with every node |
| `GET /list-servers` | 🌍 Country → upstream `host:port` map (public Firefox Remote Settings data) |
| `GET /country?uid=<name>&country=JP` | 🔁 Move the client to another country, invisibly |
| `GET /country?uid=<name>&proxy=host:2499` | 🎯 Pin an exact upstream (mutually exclusive with `country`) |
| `GET /country?uid=<name>` | ↩ Back to the recommended (REC) anycast exit |
| `GET /status` | 📊 Per-client state and pool accounting |
| `GET /ui-state` | 🖥 Everything the dashboard renders: nodes, countries, pool counts |

Register a client and use it:

```bash
curl --user "$PPC_BASIC_USER:$PPC_BASIC_PASS" \
  'https://<public_host>/<prefix>/p/foxy/register?uid=laptop'
# → {"uid":"laptop","port":20000,...}
curl --socks5-hostname <data-plane-host>:20000 https://api.ipify.org
```

mihomo (and friends) consume the gateway's subscription URL:

```
https://<public_host>/<prefix>/sub
```

Add `--api-bind-host 127.0.0.1` on a host that serves the API through the
gateway; the fronts and the advertised proxy URLs keep `--bind-host`.

DNS must resolve on the exit side (`socks5h` semantics): curl uses
`--socks5-hostname`, Firefox sets `network.proxy.socks_remote_dns=true`,
mihomo nodes are plain `socks5` type.

## 🛡️ Security & trust model

**Built for a trusted network — a tailnet, a VPN, or a LAN that you
control.** The SOCKS5 ports carry no authentication, and neither do the bare
API paths: the trust boundary is your network's egress, not this service.
`--ui-token` only keeps the dashboard off the bare root: the same actions
stay reachable at the bare API paths, so it is a convenience URL, not a gate.

Two consequences worth saying out loud:

- 🎯 The intended usage is that every client **only connects to the node it
  created with `/register`** — but nothing enforces that mapping. There is
  no client-to-node protection, so **any client on the network can reach
  any node the host has created**, use its bandwidth quota, or steer it via
  the API with a known `uid`.
- 📡 On a tailnet this is usually acceptable — membership *is* the
  authorization. On an untrusted LAN it is not: do not expose the bind
  address to the public internet.

Backend listeners are loopback-only; the token files and the state DB must
stay `0600`.

## 🔎 Observability

The wrapper keeps two records under its pool directory, both with full UTC
timestamps (the console log carries none):

- `events.jsonl` — one JSON object per lifecycle fact: `spawn` (with `why`:
  create / restore / rotate_upstream / rotate_tokens / heal / supervise),
  `exit` (the second a backend process dies, with its exit code and how
  long it ran), `front` (per public port, at most once a minute while
  clients fail: dial refused, SOCKS reply timeout, request sent but never
  answered, client that never spoke) and `probe_cycle` (token check totals).
- `logs/<uid>-<hash>.log` — each backend's own log (pass renewals,
  keepalive failures, tunnel errors), appended across restarts.

A port that stopped serving is read off the two together: the `exit` line
gives the moment and the code, the backend log the reason, the `front`
lines what clients saw and for how long.

```console
$ jq -c 'select(.uid=="laptop")' events.jsonl
$ tail -n 50 logs/laptop-*.log
```

The backend logs keep a 256 KiB tail as `.log.1`; `events.jsonl` rotates at 5 MiB and keeps the whole previous file as `.1`.

### Recovery on exit

`watch_backends()` notices a backend exit within a second, records it and
immediately schedules a replacement instead of waiting for the next poll
tick. Recovery:

- probes the instance's own five tokens (concurrently, bounded), swaps the
  unusable ones for free accounts, and rewrites the token file before the
  replacement starts — a renewal-401 exit does not respawn the same
  rejected set;
- swaps through the same buffered path as rotate and country switching: the
  new backend is ready before clients are pointed at it and the old one
  drains;
- backs off per instance: 0 s for the first exit, then 15 s, 60 s, 180 s,
  capped at 300 s. The ladder resets only after a replacement has stayed
  alive for `RECOVERY_STABLE_SECONDS` (300 s);
- a backend that dies while starting (upstream hangup during setup, a port
  already taken) is retried at once on a fresh port — up to `START_ATTEMPTS`
  (3) spawns per attempt — instead of waiting out `BACKEND_READY_TIMEOUT`
  (30 s); country switches and restores start their backend the same way;
- events `recovery` per attempt (`attempt`, `ok`, `degraded`, `delay`) and
  `spawn why=recover` for each replacement. `degraded=true` means the free
  pool could not refill the set; the survivors keep serving.

The periodic probe and `supervise()` stay unchanged as the safety nets: the
probe still marks revoked tokens dead every `--poll-interval` seconds, and
`supervise()` still restarts a backend whose exit recovery could not handle.
Known limit: a token revoked between two probes is still only noticed at the
next probe, so the instance may carry it until then.

## 🧩 Layout

```
foxyvpn/            the foxyvpn 1.0.2 package, vendored from the PyPI wheel
pyproject.toml      build metadata for `pip install .`
wrapper/
  wrapper.py                      the pool wrapper (standalone, stdlib only)
  pool.txt.example                🪙 token pool format
  auth.example.json               optional per-account metadata format
  foxyvpn-pool.service.example   systemd --user unit
```

## 🙏 Credits

- **foxyvpn** Python client — by Vauth, MIT © 2026,
  [PyPI `foxyvpn`](https://pypi.org/project/foxyvpn/). Vendored here
  verbatim from the published `1.0.2` wheel (the project's GitHub host
  currently carries its Android client; the Python source ships as a PyPI
  artifact only).
- foxyvpn describes itself as an independent Python rewrite of
  **[firefox-vpn-client](https://github.com/UjuiUjuMandan/firefox-vpn-client)**
  (Go), whose session-token pool design (`loadSessionTokenPool`,
  `activateNextPoolToken`) this service also leans on.
- The pool wrapper in `wrapper/` is the addition of this repository.
