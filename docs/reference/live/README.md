# Live reference index (sesame-1, 2026-12-03)

The running code is the behavioral source of truth (R1). Full copies are kept **outside the repository** at `~/.live-ref/` (machine-local, mode 0700) because the live files do not pass the repository's no-credentials rule: they contain PEM material, removed source symbols, and their sibling directories hold tokens. Only this index is committed.

Diff columns are `git diff --numstat live repo`, so "repo-only" lines are what the repository added and "live-only" lines are behavior the Go port must recover from the live copy.

| Live file | md5 | Lines | Repo counterpart | Repo lines | Live-only | Repo-only |
|---|---|---|---|---|---|---|
| `/tmp/pools/ipp/wrapper.py` | `72d66a0f3eef35b050e5db014d2dd9ad` | 2157 | `pools/foxyvpn-pool/wrapper/wrapper.py` | 2149 | 11 | 3 |
| `/tmp/pools/urn-pool/urnpool.py` | `9f78e7099cd352b3297fef8d688c2598` | 2029 | `pools/urn-pool/urnpool.py` | 1807 | 250 | 28 |
| `/tmp/pools/urn-pool/urn-hub.py` | `c57eaeb35f8719fb84ef85c5c6536153` | 283 | `pools/urn-pool/urn-hub.py` | 283 | 0 | 0 |
| `/tmp/pools/urn-pool/urn-speed.py` | `46df41a78a7a78cc0877ea5a02fbf7d9` | 460 | `pools/urn-pool/urn-speed.py` | 460 | 0 | 0 |
| `/tmp/pools/windscribe-pool/wspool.py` | `ceb377cb2b62c2f043472b7272e95e4a` | 1696 | `pools/windscribe-pool/wspool.py` | 1277 | 424 | 5 |
| `/home/sprite/services/shared-mihomo/register.py` | `005f546726e531ea0c98babf1af5e11a` | 348 | `shared-mihomo/api/register.py` | 210 | 155 | 17 |
| `/home/sprite/services/shared-mihomo/app/gen-provider.py` | `0ba0092ee7fda7e37686d49e1c6a2237` | 182 | `shared-mihomo/mihomo/gen-provider.py` | 153 | 72 | 43 |
| `/usr/local/sbin/vpngate-hub.py` | `b643d8e8ed0f3c0a2ce914cecb8b39e1` | 2544 | `shared-mihomo/hub/vpngate-hub.py` | 343 | 2459 | 258 |
| `/usr/local/sbin/vpngate-speed.py` | `7979fe462495df5c04f238e073ff56f3` | 1535 | `shared-mihomo/speed/vpngate-speed.py` | 335 | 1443 | 243 |
| `/tmp/pools/urn-roar/urnpool.py` | - | 1338 | none (profile variant) | - | 1338 | - |
| `/tmp/pools/urn-roar/urn-hub.py` | - | 281 | none | - | 281 | - |
| `/tmp/pools/urn-roar/urn-speed.py` | - | 447 | none | - | 447 | - |

Notes:

- Live state lives under `/tmp/pools/**`: `urn-pool/hub.sqlite` 71 MB (WAL active), `hub-open.json` 3.4 MB, `windscribe-pool/wspool.py` is the 8096 host snapshot.
- `urn-roar` is a separate live deployment (2,066 lines across three files), not a variant of the standard urn role; KTD8's profile-vs-exclusion decision uses this index.
- The Go port's diff baseline is the live copy, not the repo copy, wherever the two disagree.
