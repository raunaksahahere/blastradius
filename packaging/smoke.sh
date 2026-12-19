#!/usr/bin/env bash
# Check an installed blastradius: smoke.sh [COMMAND]
set -euo pipefail
cd "$(dirname "$0")/.."
command=${1:-blastradius}

version=$(sed -n 's/^version = "\(.*\)"/\1/p' Cargo.toml | head -n 1)
test "$("$command" --version | tr -d '\r')" = "blastradius $version"

# The engine, and output beyond ASCII.
"$command" simulate examples/orders/scenario.json | grep -q '█'

# The PostgreSQL driver loads: a refused connection is reported, not a crash.
status=0
output=$("$command" check examples/orders/migration.sql -w examples/orders/workload.yaml \
  --dsn 'postgresql://nobody@127.0.0.1:1/none' 2>&1) || status=$?
test "$status" -eq 2
grep -q 'cannot connect to the shadow database' <<<"$output"
echo "blastradius $version works"
