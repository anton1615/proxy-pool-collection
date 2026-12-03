#!/bin/sh
# Syntax-check every shipped inline dashboard script with node --check.
set -eu
cd "$(dirname "$0")/.."
command -v node >/dev/null || { echo "check-ui: node not installed, skipped"; exit 0; }
tmp=$(mktemp --suffix=.js)
trap 'rm -f "$tmp"' EXIT
fail=0
for html in webui/index.html webui/ray.html shared-mihomo/webui/ui.html internal/urn/ui.html internal/ws/ui.html; do
    awk '/<script>/{flag=1;next}/<\/script>/{flag=0}flag' "$html" > "$tmp"
    if [ -s "$tmp" ]; then
        node --check "$tmp" || { echo "check-ui: $html FAILED"; fail=1; }
    fi
done
exit "$fail"
