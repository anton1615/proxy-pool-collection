#!/bin/sh
# Parity harness self-check: two mock surfaces must compare identical.
set -eu
cd "$(dirname "$0")/.."
export GOCACHE=${GOCACHE:-/data/home/.cache/go-build}
export GOTMPDIR=${GOTMPDIR:-/data/tmp}
CGO_ENABLED=0 go build -trimpath -o /tmp/ppc-parity ./cmd/ppc
go test ./internal/parity
/tmp/ppc-parity mock-upstream 18181 >/tmp/ppc-parity-a.log 2>&1 &
a=$!
/tmp/ppc-parity mock-upstream 18182 >/tmp/ppc-parity-b.log 2>&1 &
b=$!
trap 'kill $a $b 2>/dev/null || true' EXIT
sleep 1
/tmp/ppc-parity parity --a http://127.0.0.1:18181 --b http://127.0.0.1:18182 \
  --case '/status' --case '/nodes' --case '/providers/proxies/hub'
echo "parity.sh: self ok"
