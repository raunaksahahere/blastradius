#!/usr/bin/env bash
# Run every check, in parallel, against one or more PostgreSQL servers.
#
#   scripts/check.sh [DSN...]     default: the server from compose.yaml
#
# The Python suite mostly waits on real time, so it is split into groups. The
# last group is everything the others leave out.
set -uo pipefail
cd "$(dirname "$0")/.."

servers=("$@")
[ $# -gt 0 ] || servers=(postgresql://postgres:postgres@127.0.0.1:54329/postgres)
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT

fidelity=(
  "test_fidelity and (lock-queue or retry)"
  "test_fidelity and (pool-exhaustion or lock-timeout)"
  "test_fidelity and (sampled-workload or concurrent-index)"
)
groups=("${fidelity[@]}" "test_capture")
rest="not test_capture"
for group in "${fidelity[@]}"; do rest+=" and not ($group)"; done
groups+=("$rest")

lint() {
  cargo fmt --all --check && cargo clippy -q --workspace --all-targets -- -D warnings &&
    uv run --no-sync ruff format --check && uv run --no-sync ruff check && uv run --no-sync mypy
}
core() {
  for server in "${servers[@]}"; do
    BLASTRADIUS_TEST_DSN=$server cargo test -q -p blastradius-core || return 1
  done
}

uv sync -q || exit 1
names=() pids=()
start() { # name command...
  local name=$1
  shift
  "$@" >"$logs/${#names[@]}" 2>&1 &
  names+=("$name") pids+=($!)
}
start lint lint
start core core
for server in "${servers[@]}"; do
  for i in "${!groups[@]}"; do
    start "pytest $((i + 1))/${#groups[@]} ${server##*@}" env BLASTRADIUS_TEST_DSN="$server" \
      uv run --no-sync pytest -q -p no:cacheprovider --tb=short -k "${groups[$i]}"
  done
done

failed=0
for i in "${!pids[@]}"; do
  if wait "${pids[$i]}"; then
    echo "ok    ${names[$i]}: $(tail -n 1 "$logs/$i")"
  else
    failed=1
    echo "FAIL  ${names[$i]}"
    cat "$logs/$i"
  fi
done
exit $failed
