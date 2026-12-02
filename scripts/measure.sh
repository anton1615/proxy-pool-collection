#!/bin/sh
# Sample pool-attributed RSS and CPU for matching command lines.
# usage: scripts/measure.sh <seconds> <pattern...>
# Prints one line per pattern: rss_kb cpu_ticks samples
set -eu
secs="${1:?usage: measure.sh <seconds> <pattern...>}"
shift
end=$(( $(date +%s) + secs ))
for pat in "$@"; do
  rss=0; ticks=0; n=0
  while [ "$(date +%s)" -lt "$end" ]; do
    line=$(ps -eo rss=,pcpu=,args= | grep -F -- "$pat" | grep -v grep || true)
    if [ -n "$line" ]; then
      cur=$(printf '%s\n' "$line" | awk '{s+=$1; c+=$2} END {printf "%d %d", s, c*100}')
      set -- $cur
      rss=$((rss + $1)); ticks=$((ticks + $2)); n=$((n + 1))
    fi
    sleep 5
  done
  if [ "$n" -gt 0 ]; then
    printf '%s\trss_kb=%d\tcpu_pct_x100=%d\tsamples=%d\n' "$pat" $((rss / n)) $((ticks / n)) "$n"
  else
    printf '%s\tno matches\n' "$pat"
  fi
done
