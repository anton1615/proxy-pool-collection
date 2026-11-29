# 🗂 proxy-pool-collection

**Six self-hosted proxy pools, one URL.** `proxy-pool-collection` wraps
six separate services — [foxyvpn-pool][foxy], [urn-pool][urn],
[windscribe-pool][windscribe], a first-party shared-mihomo VPNGate pool, a
Rayobyte quota pool, and a first-party AdGuard account pool — behind a single
stdlib **reverse proxy** and one web page: a left sidebar switches pools with no page reload, and each pool keeps
its own dashboard (unchanged UI) inside the same tab.

<p align="center">
  <img src="docs/images/dashboard-windscribe.png" alt="Proxy Pool Collection — Windscribe tab: one card per client with rotate, quota and node health; identifiers masked." width="100%">
</p>

> Live deployment screenshot, identifiers masked (host, tailnet IP, port, node addresses, client uids and the unauthenticated dashboard alias). OCR-verified: zero hits for any sensitive regex.

Design borrowed from the upstream pools — same left-sidebar `UI_HTML` card
pattern, same `const BASE = location.pathname` relative-URL mounting trick —
extended with a first-party reverse proxy and a first-party VPNGate dashboard.

> Unofficial community software. Not affiliated with or endorsed by Mozilla,
> URnetwork, Windscribe, or VPNGate. Only use it with accounts and
> subscriptions you are authorized to use, in accordance with each provider's
> terms of service.

[foxy]: https://github.com/anton1615/foxyvpn-pool
[urn]: https://github.com/anton1615/urn-pool
[windscribe]: https://github.com/anton1615/windscribe-pool

## ✨ Highlights

- 🖥 **One page, six pools** — FoxyVPN, URnetwork, Windscribe, VPNGate,
  Rayobyte and AdGuard behind a single URL with a left sidebar; each tab is its
  own dashboard, byte-identical upstream where a `UI_HTML` exists
- 🔋 **AdGuard quota self-management** — the ledger `adguard_register`
  produces becomes per-client ports: one account per port, metered locally,
  swapped before the monthly allowance runs dry without changing the port
- 🔁 **VPNGate is a first-party pool, not scraped wrappers** — mihomo
  `mixed` listeners, `register.py` (`/register` `/rotate` `/node` `/status`),
  a provider generator filtering the official VPNGate node lists, an official-only
  hub and a public-source speed daemon
- 🎛 **The VPNGate tab matches the others** — card-per-client, port +
  current node, alive badge, and one **Rotate** button; no quota row, because
  VPNGate has no per-account quota
- 🛡 **Hardened unified view** — fixed upstreams (no `urljoin`, no open relay),
  SSRF-traversal rejection, header allowlist, `Host` check, no server-side 3xx
  follow, same-origin `Location` rewritten under the prefix, loopback by default
- 🧾 **No credentials in the repo** — every live value lives in `*.example`
  files and a gitignored runtime set; the brand claim is *service architecture
  only*
- ⚡ **Two ways to run** — `python3 webui/server.py` for the bare-metal
  deployment (no database, no extra deps), or `docker compose up` for a
  one-command demo; the Compose stack adds no runtime dependency to the
  bare-metal path

## 🤔 Why wrap pools this way?

Five pools solve five different problems; the three vendored upstreams each
already ship a good dashboard. What's missing is the \*\*one-URL switchboard\*\*
and a reproducible, credential-free repository describing them all.

| Concern | Separate dashboards | Proxy Pool Collection |
|---|---|---|
| One status page | Visit 3–6 URLs, remember 6 tokens | One page, one URL, six sidebar tabs |
| Fresh clone reproduces | Five separate services, differing deploy docs | One clone, all five pools versioned together |
| VPNGate dashboard | None upstream (first-party only) | Card dashboard with Rotate, matches the family |
| Credentials in repo | Each pool's README says "bring your own" | Every live value externalized; a scanner proves it |
| Upstream updates | Pull four repos, reconcile four layouts | Subtrees pinned to SHAs; update one at a time |

> The 3 vendored upstreams ship their own `UI_HTML`; this repo mounts them under
> a path prefix and proxies everything the relative-URL dashboard needs. The
> VPNGate and Rayobyte dashboards are first-party, in the same house style.

## 🧠 How it works

```mermaid
flowchart LR
  B[Browser · one URL] --> S[webui/server.py · stdlib reverse proxy]
  S -->|/p/foxy/*| F[foxyvpn-pool · byte relay · :8080]
  S -->|/p/urn/*| U[urn-pool · seedphrase pool · :8090]
  S -->|/p/ws/*| W[windscribe-pool · OpenVPN tunnels · :8094]
  S -->|/p/vg/* static| V[VPNGate ui.html · cards + Rotate]
  V -->|/p/vg/api/*| R[register.py :8095]
  S -->|/p/ray/* static| Y[Rayobyte ui.html · read-only cards]
  Y -->|/p/ray/api/*| RP[raypool_svc.py :8096]
  S -->|/p/adguard/*| G2[adguardpool.py :8098 · own UI_HTML]
  G2 -->|ledger| AL[(adguard accounts.jsonl)]
  R --> C[mihomo external-controller :7910]
  H[vpngate-hub · official sources] --> J[(publish/hub-nodes.json)]
  J --> G[gen-provider.py · clean filter]
  G --> P[providers/hub-nodes.yaml]
  P --> C
  D[vpngate-speed.py · public sources] --> J
```

Two layers, both self-contained:

1. **Control planes** — each pool is a small stdlib service that turns a
   shared account/token pool into per-client SOCKS5 exits (byte-relay swap,
   quota self-management, stable ports).
2. **Unified view** — a reverse proxy serving five tabs; the VPNGate pool
   exposes no quota concept, so its cards show exit node + a single Rotate
   button (≈ urn-pool's "rotate, no picker" UX); the Rayobyte tab is read-only.

## 🦊 FoxyVPN / 🌀 URnetwork / 🐋 Windscribe / 🌐 VPNGate / 🛰️ Rayobyte

| Tab | Source | UI |
|---|---|---|
| 🦊 FoxyVPN | `pools/foxyvpn-pool/` (subtree, pinned) | upstream embedded `UI_HTML` |
| 🌀 URnetwork | `pools/urn-pool/` (subtree, pinned) | upstream embedded `UI_HTML` |
| 🐋 Windscribe | `pools/windscribe-pool/` (subtree, pinned) | upstream embedded `UI_HTML` |
| 🌐 VPNGate | `shared-mihomo/` (first-party) | `shared-mihomo/webui/ui.html` |
| 🛰️ Rayobyte | host `ray-pool` (external API) | `webui/ray.html` (first-party, read-only) |
| 🔋 AdGuard | `pools/adguard-pool/` (first-party) | pool's own `UI_HTML` |

Three upstream pools are vendored **byte-identical** as git subtrees pinned to
SHAs pinned in each subtree. The rewind point for every
upstream update is one subtree; the byte-identical diff is the safety net.

The VPNGate/shared-mihomo half is first-party: HTTP API (`register.py`), mihomo
config + provider generator, official-only hub (`vpngate-hub.py`), public-source
speed daemon (`vpngate-speed.py`), and the Rotate dashboard.

## 🚀 Install

### Bare metal

Needs Python 3.11+; no other dependencies.

```bash
git clone https://github.com/anton1615/proxy-pool-collection.git
cd proxy-pool-collection
cp webui/config.example.json webui/config.json
# edit webui/config.json: each pool's upstream base URL + tab path + listen/port
python3 -m unittest discover -s tests -v
python3 webui/server.py
```

Open the printed URL (default `http://127.0.0.1:8787/`). The shell always
works: a tab whose upstream is down shows a clean error panel; the other tabs
keep working. Binding a tailnet address is an explicit opt-in in `config.json`
(`listen`), and is not automatic — the shell is an **unauthenticated** reverse
proxy and its trust boundary is the network it binds.

### One-command demo (Docker Compose)

Needs Docker Engine with the Compose plugin. No build step, no config copy:

```bash
git clone https://github.com/anton1615/proxy-pool-collection.git
cd proxy-pool-collection
docker compose up
```

Open `http://127.0.0.1:8787/`. All five tabs render with mock data — a single
stdlib service stands in for every upstream, so no real pool accounts, VPN
tunnels, or mihomo are involved. `docker compose down` stops the demo. The
stack runs the same `webui/server.py` unchanged from the official
`python:3.11-slim` image, mounting `docker/config.example.json` via
`PPC_CONFIG`; edit that file (or repoint `PPC_CONFIG`) to wire real pools.

This path is **demo/dev only**. The port is published on `127.0.0.1` because
the shell is unauthenticated; see Security & trust model below.

Still on the bare-metal path, the 4th pool's services each ship a
`config.example.env` and a systemd unit under
`shared-mihomo/{api,mihomo,hub,speed}/`:

```bash
cp shared-mihomo/api/config.example.env shared-mihomo/api/config.env
# fill in SHARED_MIHOMO_API, SHARED_MIHOMO_REG_STATE, ...
sudo systemctl enable --now shared-mihomo-reg.service
```

`shared-mihomo/mihomo/ovpn-template.example.json` is the placeholder for the
`ovpn-template.json` the generator loads at runtime.

## 🖥️ Web UI

One page; left sidebar; five tabs. Three tabs show the pool's own dashboard —
no rewrite, no visual translation, because every upstream `UI_HTML` uses the
same relative-`BASE` convention; VPNGate and Rayobyte are first-party dashboards
in the same style.

- 🦊 FoxyVPN — clients, ports, origins, quota, region switch
- 🌀 URnetwork — clients, ports, exits, quota left, relays
- 🐋 Windscribe — cards with ports, exit, quota used, node health
- 🌐 VPNGate — cards with ports, exit node, alive badge, **Rotate** button
- 🛰️ Rayobyte — read-only quota cards: accounts, live endpoints, remaining MB,
  client ports/nodes
- 🔋 AdGuard — cards with ports, masked account, quota used and left, node,
  status and a single **Rotate** button

The screenshot at the top of this file is a live Windscribe tab.

## ⚙️ HTTP API (the 4th pool's external contract)

`register.py` (stdlib) listens on port `8095` by default and manages the mapping
`uid → local port → provider node`:

```bash
GET /register?uid=<name>   # allocate a free port, pin one random alive exit
GET /rotate?uid=<name>     # re-roll the same port to a new random exit
GET /node?uid=<name>&name=<node>  # pin a specific node
GET /nodes                  # every node name in the provider
GET /status                 # current uid → port/node mapping
GET /delete?uid=<name>      # release the port
```

All responses are JSON; no auth (trust boundary = the network, like the pools).
See `shared-mihomo/api/register.service.example` for the systemd unit.

## 🛡 Security & trust model

- The shell is an **unauthenticated reverse proxy**. Its trust boundary is the
  network it binds; there is no login, no session, no CSRF token.
- The pools themselves were already unauthenticated on the host.
- The Compose demo publishes its port on `127.0.0.1` only (`127.0.0.1:8787:8787`).
  A bare `8787:8787` would bind all host interfaces and expose this
  unauthenticated proxy to any network peer. `host_allowlist` is a forgeable
  `Host`-header check, **not** IP access control — the loopback publish is the
  boundary. Pointing the demo config at real pools is the operator's
  responsibility, not a trust boundary this project provides.
- It is **not an open relay**: upstream URLs are built by string concatenation
  (no `urljoin`), `..`/leading `//` paths are rejected, only an allowlisted
  header set is forwarded, `Host` is replaced with the upstream host, upstream
  3xx is never followed server-side, and same-origin `Location` is rewritten
  back under `/p/<pool>/`.
- The VPNGate hub consumes only official public VPNGate sources — the official
  CSV endpoint and the official client data-file endpoint. No third-party
  credential extracted from a decompiled binary, no GP pipeline, no Cloudflare
  KV push, no keyed/scraped risk scoring.
- Credentials (CA/cert/key, foxyvpn tokens, urn seedphrases, windscribe accounts)
  are **never** committed; `scripts/sanitize_scan.py` enforces this for
  first-party files.
- Vendored upstream subtrees are byte-identical to their pinned commits.

## 🧩 Layout

```
.
├── README.md
├── docker-compose.yml          # one-command demo stack
├── docker/                     # demo-only config + single mock upstream
│   ├── config.example.json     # all five pools -> one mock on :8080
│   └── mock_upstream.py        # stdlib HTTP mock
├── webui/                      # the unified shell
│   ├── server.py               # stdlib reverse proxy (SSRF-safe)
│   ├── index.html              # left-sidebar tab shell
│   ├── windscribe_host.py      # serves the Windscribe host snapshot
│   └── config.example.json
├── pools/
│   ├── foxyvpn-pool/           # subtree · pinned · upstream untouched
│   ├── urn-pool/              # subtree · pinned · upstream untouched
│   ├── windscribe-pool/       # subtree · pinned · upstream untouched
│   └── adguard-pool/          # first-party · ledger → per-client ports
├── (local only, not tracked)
│   └── windscribe-host-webui/  # deployed Windscribe UI snapshot
├── shared-mihomo/             # first-party, sanitized
│   ├── api/register.py        # uid→port→node, rotate, delete
│   ├── mihomo/                # config.yaml.example, gen-provider.py, units
│   ├── hub/                   # vpngate-hub.py · official sources only
│   ├── speed/                 # vpngate-speed.py · public sources only
│   └── webui/                 # VPNGate Rotate dashboard (ui.html)
├── docs/
│   └── images/dashboard-windscribe.png   # masked
├── scripts/sanitize_scan.py
└── tests/
```

## 🧪 Tests

```bash
python3 -m unittest discover -s tests -v
```

Playwright browser smoke (desktop + mobile, five tabs, zero JS errors):

```bash
python3 -m unittest tests.test_integration_smoke -v
```

Skill note: the screenshot at the top of this file was verified by two
full-resolution OCR sweeps against every sensitive regex; the masked artifact is
what is committed, never the original.

## 🙏 Credits

- **foxyvpn-pool** by anton1615 — MIT © anton1615
- **urn-pool** by anton1615 — MIT © anton1615
- **windscribe-pool** by anton1615 — MIT © anton1615
- shared-mihomo, vpngate-hub, vpngate-speed, the unified shell and the VPNGate
  dashboard — first-party components (MIT)

Internal inventory and implementation plan are kept local and untracked; this repo ships the service architecture only.
