# 🗂 proxy-pool-collection

**Five self-hosted proxy pools, one URL.** `proxy-pool-collection` wraps
five existing, separate services — [foxyvpn-pool][foxy], [urn-pool][urn],
[windscribe-pool][windscribe], a first-party shared-mihomo VPNGate pool, and a
Rayobyte quota pool — behind a single stdlib **reverse proxy** and one web
page: a left sidebar switches pools with no page reload, and each pool keeps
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

- 🖥 **One page, five pools** — FoxyVPN, URnetwork, Windscribe, VPNGate and
  Rayobyte behind a single URL with a left sidebar; each tab is its own
  dashboard, byte-identical upstream where a `UI_HTML` exists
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
| One status page | Visit 3–5 URLs, remember 5 tokens | One page, one URL, five sidebar tabs |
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

The screenshot at the top of this file is a live Windscribe tab.

## ⚙️ HTTP API (the 4th pool's external contract)

`register.py` (stdlib) listens on port `8095` by default and manages the mapping
`uid → local port → provider node`:

```bash
GET /register?uid=<name>[&scope=global]   # allocate a free port, pin one random
                            # exit from the hub's alive list (scope=global: any alive node)
GET /rotate?uid=<name>[&scope=global]     # re-roll the same port to a new random exit
GET /cooldown?uid=<name>&mode=<short|long>[&target=<node|ip>][&cidr=<1-32>]
                            # keep this uid off the target for 1h (short) or 24h (long);
                            # an omitted target is the uid's current node
GET /node?uid=<name>&name=<node>  # pin a specific node
GET /nodes                  # every node name in the provider
GET /status                 # current uid → port/node mapping
GET /delete?uid=<name>      # release the port
```

Later picks for that uid leave cooled targets, their exit IPs, and their
network blocks out. A pick that had to ignore the cooldown answers with
`warning: "cooldown_ignored"`, and a rotate that keeps the node answers
`warning: "unchanged"`; both values can arrive comma-separated.
A `cooldown.json` left by an earlier build of this API, `{uid: {exit IP:
until}}` at the same path, is read as cooled exit IPs and rewritten in this
shape by the next change.

Each `register` answer carries `proxy`, the client's `http://<host>:<port>` URL.
`<host>` is `SHARED_MIHOMO_ADVERTISE` when that is set, else the host of
`SHARED_MIHOMO_API`: set it where the controller is reached on loopback but
clients dial another address.

All responses are JSON. On the gateway host the API binds loopback only and
answers under the gateway's `/<prefix>/p/vg/api/<route>` shape with the Basic
credential; the bare port is not an entry. A host without a gateway keeps
the network-as-boundary rule, like the pools.
See `shared-mihomo/api/register.service.example` for the systemd unit.

## 🌐 Public gateway (Tailscale Funnel)

`webui/gateway/` is a separate stdlib service in front of the shell, published
to the internet through Tailscale Funnel: it opens the dashboard, the control
endpoints, and phone traffic from FlClash to the owner, behind one secret path
prefix. `webui/server.py` and the pools are untouched, and tailnet access
stays exactly as it is.

### What it exposes

The gateway binds the loopback address only; Funnel is the only way in. Two
Funnel listeners feed its two ports:

| Request on your Funnel hostname | Funnel listener → gateway port | Serves |
|---|---|---|
| `/<prefix>/sub` | `--https 443` → `http_port` (example `17878`) | The subscription, age-encrypted; no other credential |
| `/<prefix>/` and every other path under the prefix | `--https 443` → `http_port` | The webui and every pool API, behind HTTP Basic auth |
| `/<prefix>/vless/<pool>/<uid>` | `--tls-terminated-tcp 8443` → `relay_port` (example `17879`) | VLESS over WebSocket: one node per pool instance |

Every other request, the root included, gets an empty `404` and reaches
nothing. A request under the prefix without the Basic credential gets an
empty `401`.

### Secrets

Three secrets protect this surface, each replaceable on its own, and nothing
else does: the path prefix, the Basic credential, and the VLESS UUID.
Generate each from a CSPRNG:

```bash
python3 -c 'import uuid; print(uuid.uuid4())'        # prefix
python3 -c 'import uuid; print(uuid.uuid4())'        # vless_uuid: run again, a different UUID
python3 -c 'import secrets; print(secrets.token_hex(32))'  # basic_pass: 32 random bytes
age-keygen -o key.txt                                      # on a workstation, never on the pool host
```

- The prefix must be lowercase, which `uuid.uuid4()` prints.
- `age-keygen` prints `Public key: age1…`: that is `age_recipient`. `key.txt`
  holds the matching secret key (`AGE-SECRET-KEY-1…`); it stays on the
  workstation and goes only into FlClash.
- `basic_pass` must carry at least 16 random bytes; `token_hex(32)` gives 32.
  A human-chosen password is outside the threat model.

### Config

The gateway reads one JSON file, named by `PPC_GATEWAY_CONFIG`, and refuses
to start on the example values. Keep the config and the state directory
**outside the checkout** — `scripts/sanitize_scan.py` reads every file under
`webui/` — with the config at mode `0600` and both owned by the user the
gateway runs as:

```bash
sudo install -d -m 0700 -o proxy /etc/ppc-gateway /var/lib/ppc-gateway/state
sudo install -m 0600 -o proxy webui/gateway/config.example.json /etc/ppc-gateway/config.json
sudoedit /etc/ppc-gateway/config.json
# Only when a first-party unit calls the gateway (the rotate example does):
# PPC_GATEWAY_URL, PPC_BASIC_USER and PPC_BASIC_PASS, readable by its unit.
sudo install -m 0600 -o proxy /dev/null /etc/ppc-gateway/client.env
sudoedit /etc/ppc-gateway/client.env
```

Then fill in, beyond the secrets:

- `shell_url` is the shell the gateway forwards to. It must name an address
  the shell accepts connections on **and** that passes the shell's
  `host_allowlist` — the gateway sends `Host:` with the host of `shell_url`.
  One shell serves everything: `listen` on `127.0.0.1`, a `port` of its own,
  that loopback address in `host_allowlist`, started with `PPC_CONFIG` naming
  its config; with the stock `webui/config.json` that is
  `http://127.0.0.1:8787`. Its `pools.<id>.upstream` entries name
  `127.0.0.1` once each pool API is bound to loopback (`--api-bind-host` /
  `API_BIND_HOST`); until then they name the pool API's data-plane address.
  The shell that used to answer on the tailnet retires with that move.
- The gateway serves every pool by default — `foxy`, `urn`, `ws`, and `vg` —
  and the shell's config must carry each one it serves. A served pool the
  shell does not know makes every `/sub` answer `502` until its config does.
  To retire a pool, leave it out of the gateway's `pools` (for example
  `["foxy", "urn", "ws"]`) before it leaves the shell's config.
- `public_host` is your Funnel hostname — the `.ts.net` name that
  `tailscale funnel status` prints, without the scheme. `public_port` is the
  Funnel `--tls-terminated-tcp` port (8443 in the example) that feeds the
  relay, and the port on every VLESS node.
- `state_dir` is where the gateway writes its own mihomo config and its
  listener-port map: `/var/lib/ppc-gateway/state` above.
- `mihomo_bin` is the gateway's own mihomo binary, no older than the version
  the repository already documents: **v1.19.31**
  (`shared-mihomo/mihomo/config.yaml.example`). Leave it empty and
  the gateway only talks to an existing controller on `controller_port`.
- The example loopback ports `17878`–`17980` overlap no port the repository
  documents.
  `listener_port_base`–`listener_port_max` must leave one port for every
  instance of the served pools: the example range holds 100, and a host with more
  instances needs a wider one.

### Cutover: one entry

The order keeps every caller working while the entries move:

1. Move the callers first — the rotate unit and any script that curls a pool
   API — to the gateway's prefixed URL with the Basic credential.
2. Point the loopback shell's `pools.<id>.upstream` at `127.0.0.1` for one
   pool, set that pool's API bind to loopback, restart the pool, and confirm
   `/<prefix>/p/<pool>/status` answers through the gateway before the next
   pool. The binds: urn `--api-bind-host 127.0.0.1`, the foxyvpn wrapper
   `--api-bind-host 127.0.0.1`, windscribe `API_BIND_HOST=127.0.0.1`, and the
   vpngate API's `SHARED_MIHOMO_REG_BIND=127.0.0.1` (its default).
3. Restart urn last and outside a registration round: its restart restores
   every instance and interrupts its fronts meanwhile.
4. Confirm the former ports refuse — `nc -z <host> 8080` and the like — then
   retire the tailnet shell. The SOCKS fronts stay on their tailnet address.

Rollback: rebind the pool's API to its old address first (drop the flag and
restart), then start or reconfigure the old reader; a reader that still points
at the gateway works throughout the move.

### Funnel on or off

Funnel needs MagicDNS, HTTPS certificates, and the Funnel node attribute on
the tailnet; the first `tailscale funnel` run asks you to approve enabling it
and sets up the latter two ([Funnel docs][ts-funnel]). The gateway runs the
`tailscale funnel` commands itself, so the account it runs as must be
allowed to: `sudo tailscale set --operator=<that account>`.

Two optional config keys decide whether the public entry exists. Both take
effect at the next gateway restart, in either direction:

- `funnel` — `true` (the default) or `false`.
- `funnel_https_port` — the Funnel HTTPS port: `443` (the default), `8443`,
  or `10000`, the only three Funnel serves HTTPS on.

| `funnel` | At every start the gateway | Serves |
|---|---|---|
| `true` | publishes both listeners, then binds its loopback ports | The dashboard, the pool APIs, the subscription, and the relay, as above |
| `false` | withdraws both listeners, then binds nothing | Nothing. The shell and every pool API answer on the tailnet as they always have, `cooldown` and `rotate` included |

```bash
tailscale funnel --bg --https=443 http://127.0.0.1:17878
tailscale funnel --bg --tls-terminated-tcp=8443 tcp://127.0.0.1:17879
```

With `funnel: true` these two run at every start; `--bg` keeps both
listeners across reboots and `tailscale down` / `up`. With `funnel: false`
the gateway reads `tailscale serve status --json` and turns off each of the
two that is still up; one already down is left alone, since tailscale
refuses its `off`:

```bash
tailscale funnel --https=443 off
tailscale funnel --tls-terminated-tcp=8443 off
tailscale funnel status    # lists nothing
```

- `--https=443` is Funnel's HTTP mode: webui, API, and subscription.
- `--tls-terminated-tcp=8443` is the TLS-terminated TCP passthrough that
  feeds the relay. Funnel's HTTP mode carries WebSockets unreliably, so proxy
  traffic takes this second port.
- No `--proxy-protocol`: the gateway reads plain HTTP and plain TCP.
- When another service holds 443, set `funnel_https_port` to `10000` and
  import `https://<your Funnel hostname>:10000/<prefix>/sub`; the examples
  keep 443.

A `tailscale` command that fails stops the gateway before it serves, with
the command and tailscale's last line in its log. Once the TCP listener is
off, `tailscale funnel status` may still print `funnel=on for
<hostname>:8443, but no serve config`: tailscale keeps that flag and
forwards nothing. Leave it. `tailscale funnel reset` and the bare
`tailscale funnel off` do clear it, by removing every serve configuration
on the node, other services' included.

Funnel is in beta and its CLI changed in 1.52; the
[`tailscale funnel` reference][ts-funnel-cli] is authoritative for these
flags.

### Import into FlClash

The subscription is encrypted to your age public key, so a leaked profile URL
yields ciphertext only. In FlClash, add a profile of type **URL**:

- URL: `https://<your Funnel hostname>/<prefix>/sub`
- Age secret key: the `AGE-SECRET-KEY-1…` line from `key.txt`

FlClash sends no custom headers when it fetches a profile, so the
subscription is the one path under the prefix that needs no Basic auth. It
reflects the instances that exist when it is fetched: a `register` shows on
the next fetch. After the last instance of a pool goes away, the pool keeps
its listeners for fifteen minutes, because a pool that restarts reports
empty before its instances are back; until then the subscription answers
`502`, and after that the pool's nodes and group disappear. The gateway
reads the pools its config names — `foxy`, `urn`, `ws`, and `vg` by default
— through the shell, with one node per instance, named
as the pool's own `/sub` names it (`foxyvpn-<uid>`, `urn-<uid>`, `ws-<uid>`,
`vg-<uid>`), and one group per pool. Rayobyte is not read.

### Live check

Run once, in this order, before relying on the gateway. It expects the
example `idle_timeout` of `900` seconds, so the idle hold in step 7 outlasts
it.

0. With the gateway started, open one raw WebSocket handshake from the
   pool host to `127.0.0.1:<relay_port>/<prefix>/vless/<pool>/<uid>` of one
   instance and confirm it answers `101`. This proves the relay and the
   listener off the public path.
1. `funnel: true` published both Funnel listeners at that start; `tailscale
   funnel status` lists both.
2. Fetch `/<prefix>/sub` twice: both bodies start with
   `-----BEGIN AGE ENCRYPTED FILE-----`, and the two bodies differ.
3. After a request that gets a `404`, a wrong-password `401`, a `HEAD`
   request, and one `register` call, the gateway log holds no prefix, no
   credential, and no request line; the `register` call shows only its path,
   without the prefix or the query.
4. Import the profile into FlClash and confirm it lists the instances.
5. Send one request through a node and confirm it exits via that instance.
6. Change the VLESS UUID on one imported node, send one request through it,
   and confirm it fails and that the instance opened no outbound connection.
   Then restore the UUID.
7. Hold one relay stream idle for sixteen minutes, past the `900`-second
   `idle_timeout`, and confirm it is closed; then run a sustained download
   and record its throughput. The close shows the idle deadline holds; the
   download shows whether the passthrough and Funnel's bandwidth limit hold.
8. Register one instance while a download runs through another — or delete a
   disposable one if no pool can register at the moment. The download
   continues.
9. On any failure from step 0 on, withdraw both Funnel listeners — the two
   `off` commands above — before reporting the failure. You judge the
   recorded throughput; a no-go withdraws both as well.

### Rotation

Every rotation is the same: edit the config, restart the gateway
(`sudo systemctl restart ppc-gateway`), then re-import where listed. A
restart drops every live proxied connection; clients reconnect.
After a start, requests wait until the gateway's mihomo is up and the inventory
is applied — seconds, up to about a minute on a slow disk. A client that holds
its connection that long gets `200`; one that gives up earlier gets nothing,
never the `502` of an unapplied inventory.

| Secret | Edit | Then | What it invalidates |
|---|---|---|---|
| Path prefix | `prefix` | Re-import the subscription | The imported subscription and every live proxy path; the old public paths answer `404` |
| Basic credential | `basic_user`, `basic_pass` | Nothing to re-import | Every browser session and every script's stored credential |
| VLESS UUID | `vless_uuid` | Re-import the subscription | Every live proxied connection: the imported nodes carry the old UUID |
| age identity | `age_recipient`, from a new `age-keygen` pair | Re-import, with the new secret key in FlClash | Nothing by itself; a leaked age secret key decrypts every subscription ever handed out, so it also forces rotating the prefix and the VLESS UUID |

A leaked path prefix lets a stranger register instances and burn free-tier
quota; rotating the prefix is the remedy.

### Hosts without systemd

The gateway runs the same way; the unit example is a convenience:

```bash
PPC_GATEWAY_CONFIG=/etc/ppc-gateway/config.json python3 webui/gateway/main.py
```

With systemd, `webui/gateway/ppc-gateway.service.example` is the unit: copy
it to `/etc/systemd/system/ppc-gateway.service`, adjust the checkout path in
`ExecStart`, then `sudo systemctl daemon-reload` and
`sudo systemctl enable --now ppc-gateway.service`.

`User=proxy` names a system account of your own: create one, or point it at
the account the shell runs as; `/etc/ppc-gateway` and the state directory
must be owned by that account.

[ts-funnel]: https://tailscale.com/docs/features/tailscale-funnel
[ts-funnel-cli]: https://tailscale.com/docs/reference/tailscale-cli/funnel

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
- The **public gateway** adds one public surface. It relies on three secrets
  generated from a CSPRNG — the path UUID prefix, the Basic credential, and
  the VLESS UUID — plus Funnel's TLS, and on nothing else: no rate limiting,
  no failed-auth lockout, no bot detection, no WAF. A human-chosen password
  is outside the threat model. The subscription is age-encrypted to the
  owner's public key, so a leaked path prefix yields ciphertext; a leaked age
  secret key decrypts every subscription ever handed out.
- Availability under a deliberate flood is **not protected**: the gateway's
  concurrency caps and deadlines bound what each held connection costs and
  cannot keep the dashboard or the data plane available. A stalled dashboard
  or refused node connections under such a flood is the accepted risk, not a
  defect.
- Once published, the Funnel hostname appears in Certificate Transparency
  logs and draws bot probes, which all end at the gateway's empty `404`. After
  the entry move the shell and the pool APIs bind loopback only: the gateway's
  prefixed paths with the Basic credential are the one entry, and a tailnet
  peer that connects to a former port is refused. The SOCKS fronts keep their
  tailnet address, because registration pipelines dial them directly.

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
│   └── windscribe-pool/        # subtree · pinned · upstream untouched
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
