# adguard-pool

**One shared AdGuard account pool, many clients.** `adguard-pool` turns the
accounts `adguard_register` harvests into a **multi-client service for your
trusted network**: every client gets its own exit behind a stable port, drawn
from the same monthly allowance pool and rotated before it runs dry.
Unofficial community software. Not affiliated with or endorsed by AdGuard.
> Only use it with accounts you are authorized to use, in accordance with
> AdGuard's terms of service.

Design follows [windscribe-pool](../windscribe-pool/README.md) and
[foxyvpn-pool](../foxyvpn-pool/README.md) — a stable port per client, quota
self-management, an HTTP API — adapted to the fact that an AdGuard exit is a
**credential, not a tunnel**.

## ✨ Highlights

- 🖥 **One pool, N clients** — every client draws from the shared account ledger
- 🚪 **A stable port per client** — allocated from a monotonic counter, so a
  subscription URL never goes stale
- 🔋 **Quota self-management** — one account per port, metered locally against
  the allowance the ledger recorded, swapped to the next account before it runs
  dry, **without the port changing**
- 🌍 **Exit changes on demand** — `/rotate` re-picks an AdGuard node; the next
  connection leaves from a different address, same port and account
- 🧾 mihomo subscription endpoint (`/sub`) plus plain SOCKS5 and HTTP `CONNECT`
- ⚙️ Full instance lifecycle: register, delete, rotate, status, accounts, nodes
- 🔒 **No credential in this pool's own state** — the ledger stays the only
  place a proxy pair lives

## 🧠 How it works

An AdGuard node is not a VPN endpoint you dial into. It answers TLS with a
per-node front domain (`SNI`), and the account's proxy credential rides in the
`CONNECT` request:

```
client ──socks5 / HTTP CONNECT──> <bind-host>:2200x   front (terminates the handshake)
                                         │
                                         │ TLS(SNI=node.sni) to node:443
                                         │ CONNECT host:port + Proxy-Authorization: Basic
                                         ▼
                                    AdGuard node ──► exit
```

So this pool has no OpenVPN, no inner SOCKS backend, and no `SO_BINDTODEVICE`:
the front resolves the client's account and node **once, at accept time**, dials
the node for that one connection, and then only moves bytes — counting them
against the account as it goes.

## 🔑 The account pool

Accounts are the ledger `adguard_register` writes; the pool never writes to it.

```json
{"email": "…", "proxy_user": "…", "proxy_pass": "…",
 "node": {"address": "2a02:…", "sni": "…"}, "quota_gb": 3.94}
```

- One account serves one client at a time. `quota_gb` is the allowance the
  registrar measured at registration, and it is the cap the pool meters against.
- At 92% of that allowance the port swaps to the next unused account. Connections
  already open keep the account they started with until they end.
- A `407` from any node means the credential was refused: that account is marked
  dead and swapped out. A timeout or TLS failure says nothing about the account,
  so the connection fails instead and the node is skipped next time.
- Allowance is treated as monthly: a month change in the state file clears the
  meters and lifts `exhausted`.

## 🚀 Install

stdlib-only Python 3.11+, plus public IPv6 (AdGuard nodes are IPv6-only).

```bash
git clone <this repo> ~/adguard-pool
cd ~/adguard-pool/pools/adguard-pool
cp examples/config.example.env config.env    # edit AG_LEDGER
python3 adguardpool.py
```

As a service:

```bash
sudo cp examples/adguard-pool.service.example /etc/systemd/system/adguard-pool.service
sudo systemctl daemon-reload && sudo systemctl enable --now adguard-pool
```

The ledger is written `0600` by the registrar and usually ends up root-owned, so
either run the service as root or point `AG_LEDGER` at a readable copy.

## ⚙️ HTTP API

| Endpoint | Meaning |
|---|---|
| `GET /register?uid=<name>` | 🚪 Reserve a client: allocate a free port and one unused account. Idempotent per name |
| `GET /delete?uid=<name>` | 🗑 Release the port and the account (its metered bytes stay spent) |
| `GET /rotate?uid=<name>` | 🔁 Re-pick a node the client has not just used; port and account unchanged |
| `GET /status` | 📊 Per-client port, masked account, quota, node and state, plus pool counters |
| `GET /accounts` | 🪙 Account pool with state and metered allowance |
| `GET /nodes` | 🌍 Known nodes |
| `GET /sub[?uid=<name>]` | 🧾 mihomo YAML (one client or all) |

Register a client and use it:

```bash
curl 'http://<host>:8098/register?uid=laptop'
# → {"uid":"laptop","port":22000,"account":"a***@…","node":"2a02:…","left_gb":3.94}
curl --socks5-hostname <host>:22000 https://api.ipify.org
```

## 🛡 Security & trust model

**Built for a trusted network — a tailnet, a VPN, or a LAN you control.** The
ports and the bare API paths carry no authentication; the trust boundary is your
network's egress.

- The pool holds proxy credentials in memory and persists only assignments,
  metered bytes and account state — never a pair.
- **Node TLS is unauthenticated.** AdGuard's node certificate is not issued for
  the front domain the handshake carries, so the connection cannot be verified
  against that name; the credential therefore crosses the path inside a session
  nobody authenticates. This is a property of the provider's protocol, not a
  setting this pool can turn on.
- AdGuard's own quota page is the authority for what is left. The pool meters
  locally and reconciles nothing, so its reading can drift from the provider's.

## 🧩 Layout

```
pools/adguard-pool/
├── adguardpool.py          # pool service: ledger, relay, API, dashboard
├── README.md
└── examples/               # config.env + systemd unit
```

Tests live in the repo's `tests/` (`test_adguard_pool.py`, `test_adguard_ui.py`).

## 🙏 Credits

- [windscribe-pool](../windscribe-pool/README.md) — the stable-port, local
  metering and quota-swap design this pool follows.
- [foxyvpn-pool](../foxyvpn-pool/README.md) — the `UI_HTML` dashboard and `/sub`
  conventions shared by the family.
- `adguard_register` — the ledger this pool consumes, and the `agproxy.py`
  handshake shape the outbound reproduces.
