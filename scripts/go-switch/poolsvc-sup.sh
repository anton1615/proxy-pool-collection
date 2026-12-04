#!/bin/bash
# Keepalive for the restored atlare pool stack on sesame-1 (no systemd here).
LOGDIR=${POOL_LOGDIR:-/var/log/poolsvc}
# One file per role ppc-switch holds: "hold" or "go", plus a lease= nobody may outstay.
MODE_DIR=${PPC_SWITCH_ROOT:-/var/lib/poolsvc}/mode
SWITCH=${PPC_SWITCH_BIN:-/usr/local/bin/ppc-switch}
mkdir -p "$LOGDIR"
mode() { head -1 "$MODE_DIR/$1" 2>/dev/null; }
ensure() { # name pattern command...
  local name=$1 pat=$2; shift 2
  local log=$name m
  # A held role is not started here, unless it is on Go: ppc-switch owns that unit.
  m=$(mode "$name")
  if [ -n "$m" ] && [ -x "$SWITCH" ]; then
    [ "$m" = go ] || return 0
    pat=$("$SWITCH" pattern go "$name") || return 0
    set -- "$SWITCH" start go "$name"
    log=$name-go
  fi
  if ! pgrep -f -- "$pat" >/dev/null 2>&1; then
    ( setsid nohup "$@" >> "$LOGDIR/$log.log" 2>&1 < /dev/null & )
    echo "$(date -u +%FT%TZ) restart $log"
  fi
}
# --- units begin ---
pass() {
  # URN direct egress: uid 65534 routes via main (spr0), bypassing the WARP TUN.
  # Tailnet replies from uid 65534 must leave via tailscale0, not spr0.
  ip rule show | grep -q "to 100.64.0.0/10 lookup 52" || ip rule add to 100.64.0.0/10 lookup 52 priority 3999
  ip rule show | grep -q "uidrange 65534-65534 lookup main" || ip rule add uidrange 65534-65534 lookup main priority 4000
  /usr/local/bin/urn-hosts-refresh.sh 2>/dev/null
  # tailscale's MagicDNS alone answered nothing for FxA one afternoon; the fallback keeps foxyvpn alive.
  if [ -w /etc/resolv.conf ] && ! grep -q '^nameserver 1.1.1.1' /etc/resolv.conf; then
    echo 'nameserver 1.1.1.1' >> /etc/resolv.conf
  fi
  ensure cf-tunnel 'api\.cloudflare\.com:443' /usr/local/bin/cf-tunnel-svc.sh
  ensure shared-mihomo '^/home/sprite/services/shared-mihomo/mihomo' /usr/local/bin/shared-mihomo-svc.sh
  ensure shared-mihomo-gen 'shared-mihomo-gen-svc\.sh$' /usr/local/bin/shared-mihomo-gen-svc.sh
  ensure shared-mihomo-reg 'register\.py$' /usr/local/bin/shared-mihomo-reg-svc.sh
  ensure vpngate-hub 'vpngate-hub-svc\.sh$' /usr/local/bin/vpngate-hub-svc.sh
  ensure vpngate-speed 'vpngate-speed\.py$' /usr/local/bin/vpngate-speed-svc.sh
  ensure vpngate-kv-backup 'vpngate-kv-backup-svc\.sh$' /usr/local/bin/vpngate-kv-backup-svc.sh
  ensure urn-hub 'urn-hub-svc\.sh$' /usr/local/bin/urn-hub-svc.sh
  ensure urn-pool 'urnpool\.py' /usr/local/bin/urn-pool-svc.sh
  ensure urn-speed 'urn-speed\.py' /usr/local/bin/urn-speed-svc.sh
  ensure windscribe 'wspool\.py' /usr/local/bin/windscribe-svc.sh
  ensure adguard-pool 'adguardpool\.py' /usr/local/bin/adguard-pool-svc.sh
  ensure ipp 'wrapper\.py.*api-port 8080' /usr/local/bin/ipp-svc.sh
  ensure rotate5m 'rotate\.py' /usr/local/bin/rotate5m-svc.sh
  ensure webui 'python3 server\.py$' sudo -u sprite bash -c 'cd /home/sprite/proxy-pool-collection/webui && exec python3 server.py'
}
# --- units end ---
expire() { # a lease nobody renewed rolls its role back to Python
  local f name lease
  for f in "$MODE_DIR"/*; do
    [ -e "$f" ] || continue
    name=${f##*/}
    lease=$(sed -n 's/^lease=//p' "$f")
    if [ -n "$(mode "$name")" ] && [ -n "$lease" ] && [ "$(date +%s)" -gt "$lease" ]; then
      echo "$(date -u +%FT%TZ) lease expired: $name back to python"
      "$SWITCH" to-py "$name" --no-pass --lock-wait 5 --reason lease-expired
    fi
  done
}
if [ "${1:-}" = "--once" ]; then pass; expire; exit 0; fi
echo "$(date -u +%FT%TZ) supervisor up"
while :; do pass; expire; sleep 60; done
