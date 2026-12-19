<p align="center">
  <img src="https://raw.githubusercontent.com/raunaksahahere/blastradius/main/docs/assets/banner.svg" alt="blastradius: predict the outage a PostgreSQL migration will cause before you run it." width="100%">
</p>

<p align="center">
  <a href="https://github.com/raunaksahahere/blastradius/actions/workflows/ci.yml"><img src="https://github.com/raunaksahahere/blastradius/actions/workflows/ci.yml/badge.svg" alt="CI status"></a>
  <a href="https://github.com/raunaksahahere/blastradius/releases/latest"><img src="https://img.shields.io/badge/release-v0.2.0-7c3aed" alt="Release v0.2.0"></a>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12 or later">
  <img src="https://img.shields.io/badge/Rust-1.88%2B-DEA584?logo=rust&logoColor=white" alt="Rust 1.88 or later">
  <img src="https://img.shields.io/badge/PostgreSQL-14%E2%80%9318-4169E1?logo=postgresql&logoColor=white" alt="PostgreSQL 14 to 18">
  <img src="https://img.shields.io/badge/platforms-Linux%20%7C%20macOS%20%7C%20Windows-475569" alt="Linux, macOS and Windows">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <img src="https://img.shields.io/badge/status-alpha-orange" alt="Status: alpha">
</p>

<p align="center">
  <a href="#install"><b>Install</b></a> ·
  <a href="#why-blastradius"><b>Why blastradius</b></a> ·
  <a href="#how-it-works"><b>How it works</b></a> ·
  <a href="#measured-results"><b>Results</b></a> ·
  <a href="#limits-read-these"><b>Limits</b></a> ·
  <a href="#documentation"><b>Documentation</b></a>
</p>

---

**Measure the locks your migration takes, simulate the queue and the pools, and see the outage before you run it.**

`ALTER TABLE ... ADD COLUMN` takes a few milliseconds. It can still take your
application down. If a slow report is reading the table, the `ALTER` waits for
it, and every later query on that table queues behind the `ALTER`. Those queries
hold their connections, the pool runs dry, and pages that never touch the table
stop loading too.

Migration linters check the SQL. They cannot see this, because it depends on
your traffic. blastradius measures the locks your migration and queries really
take, then simulates the lock queue and the connection pools.

```mermaid
flowchart LR
  M["ALTER TABLE<br/>waits for a lock"] --> Q["every later query<br/>on the table queues"]
  Q --> P["queued queries hold<br/>their connections"]
  P --> X(["pool runs dry:<br/>unrelated pages stall"])
```

```console
$ blastradius check migration.sql --workload workload.yaml
Locks that block your queries
  ALTER TABLE orders ADD COLUMN note text
    AccessExclusive on public.orders for 4ms, blocks checkout, order_history, sales_report

Prediction from 200 simulated runs
  stall           median 5.1s     p95 5.1s     worst 5.1s
  longest delay   median 5.0s     p95 5.0s     worst 5.0s
  migration time  median 5.0s     p95 5.0s     worst 5.0s

Worst case (seed 178)
Migration: completed after 5.0s
  ALTER TABLE orders ADD COLUMN note text
    waited 5.0s for AccessExclusive on public.orders, blocked by sales_report
Requests: 409 of 1042 delayed by more than 250ms or failed
  query          requests  impacted  failed  max delay
  checkout            187        72       0       4.9s
  order_history       343       141       0       5.0s
  product_page        511       196       0       4.8s
  sales_report          1         0       0        0ms
Overdue requests over time (peak 403)
  |      ▁▁▁▂▂▂▃▃▄▄▅▅▅▅▆▆▇▇▇███                                |
  -1.0s to 12.0s, migration starts at 0
Pool 'app' had no free connection for 4.9s

Safer ways to run it unchanged (p95)
  --lock-timeout-ms 250 --retries 30 --retry-delay-ms 2000
    stall 0ms, longest delay 250ms, migration completes in 6.8s
  while sales_report is not running
    stall 0ms, longest delay 3ms, migration completes in 5ms
```

`product_page` never reads `orders`. It stalls because the pool is empty.

Every alternative is simulated, not just recommended. When a statement was slow
on the shadow while it blocked queries, the report also says how to rewrite it.

## Why blastradius

| | Feature | What it means |
|:-:|---|---|
| 🔒 | **Real locks, not guesses** | Runs the migration on a throwaway clone of a shadow database and records the locks it takes and for how long. |
| 🌊 | **Queue and pool simulation** | A deterministic Rust engine replays your traffic against the lock queue and the connection pools, 200 seeded runs at a time. |
| 🛟 | **Alternatives that are simulated** | Every suggestion, such as `lock_timeout` with retries, is run through the same simulation before it is shown. |
| 🎯 | **Checked against PostgreSQL** | `blastradius verify` runs the same traffic and the real migration on a real server and compares. |
| 🧾 | **Safe to point at production** | Sampling opens one read-only connection and saves queries with `$1` in place of constants. |
| 🚦 | **CI-ready** | `check` exits 1 when the p95 stall exceeds your budget; `--format markdown` is made for pull request comments. |

## Measured results

`blastradius verify` runs the same traffic and the real migration against a real
PostgreSQL server and compares. This workload was sampled from a live server
running `pgbench`, with a transaction left open:

```console
$ blastradius verify migration.sql --workload sampled.yaml --seed 3
Prediction against real PostgreSQL (seed 3)
                        predicted     measured
  stall                      3.7s         3.7s
  longest delay              3.3s         3.6s
  impacted requests          2753         2745
  failed requests               0            0
  migration             completed    completed
  migration time             3.3s         3.3s
  predicted |                  ▁▃▄▆▇█▃                     ▁▁            |
  measured  |                  ▁▃▄▆▇█▃                     ▁▁            |
```

It was also tried on the last 200 migrations of Mastodon, with made-up traffic.
All 27 predicted stalls happened, with a length within 3% of the prediction, and
none of the 17 checked migrations predicted to be harmless caused one. See
[the details and what they do not show](docs/mastodon.md).

The test suite makes the same comparison for seven situations, including pool
exhaustion, `lock_timeout` with retries and `CREATE INDEX CONCURRENTLY`. A second
test sends thousands of random lock requests to the simulator and to a real
server, and requires the same holders and waiters after every one. Both pass on
PostgreSQL 14 to 18. It has not been tried on a large production system yet.

## Install

Download the file for your system from the
[latest release](https://github.com/raunaksahahere/blastradius/releases/latest).
Nothing else is needed, not even Python.

| System | File | How |
|---|---|---|
| Debian, Ubuntu | `blastradius_VERSION_amd64.deb`, `_arm64.deb` | `sudo apt install ./blastradius_*.deb` |
| Windows 10 or later | `blastradius-VERSION-windows-x64-setup.exe` | Run it, then open a new terminal |
| macOS | `blastradius-VERSION-macos-arm64.pkg`, or `-x86_64.pkg` for Intel | Open it |

The `.deb` needs glibc 2.35 or later: Ubuntu 22.04, Debian 12 or newer.

The installers are not signed, so Windows and macOS warn about an unknown
publisher. On Windows choose *More info*, then *Run anyway*. On macOS allow it
under *System Settings > Privacy & Security*. `SHA256SUMS` in each release lets
you check the download.

## Try it from source

Needs Rust 1.88+, [uv](https://docs.astral.sh/uv/) and Docker.

```sh
uv sync
docker compose up -d --wait
export BLASTRADIUS_DSN=postgresql://postgres:postgres@127.0.0.1:54329/shop

cd examples/orders
uv run blastradius check  migration.sql -w workload.yaml --save scenario.json
uv run blastradius verify migration.sql -w workload.yaml

# What if? A saved scenario needs no database.
uv run blastradius simulate scenario.json --lock-timeout-ms 500 --retries 20
```

## Use it on your project

1. **Shadow database.** Restore a recent copy of production somewhere else.
   Its size matters: that is where statement durations are measured.
   blastradius works on a temporary clone of it and never modifies the shadow
   itself. The role needs `CREATEDB`, and nothing else may be connected.
2. **Workload.** Let blastradius write it by watching your live database:

   ```sh
   blastradius sample --dsn "$PRODUCTION_DSN" --seconds 300 -o workload.yaml
   ```

   Then set the real pool sizes and add what was not running at the time, such
   as nightly reports and backups. You can also write the file by hand, as in
   [`examples/orders/workload.yaml`](examples/orders/workload.yaml).
3. **CI.** Set a budget. `check` exits with 1 when the p95 stall exceeds it,
   and with 2 on errors.

   ```sh
   blastradius check migrations/*.sql -w workload.yaml --max-stall-ms 1000
   ```

   Files run in the order given, each in its own transaction, and `-` reads
   standard input, for tools that can print their SQL. `--format markdown` is
   made for pull request comments and `--format json` for scripts.

   Migrations written in a framework's own language have to be turned into SQL
   first, for example with `python manage.py sqlmigrate` in Django,
   `alembic upgrade --sql` or Rails' log of a run on an empty database.

| Workload field | Meaning |
|---|---|
| `pools` | Pool names and sizes |
| `connection_overhead_ms` | How long a connection stays taken after each query: network, driver, application (0). `sample` fills in the network part |
| `slo_ms` | Extra latency that counts as impacted (250) |
| `horizon_ms` | Length of traffic after the migration starts (30000) |
| `warmup_ms` | Length of traffic before it starts (automatic) |
| `queries[].sql` | One statement; it runs on the clone, then rolls back. With `$1` placeholders it is planned, not run |
| `queries[].locks` | Instead of `sql`: the locks held, such as `public.orders: [AccessShareLock]` |
| `queries[].pool` | Pool it uses (`app`) |
| `queries[].rate_per_sec` | Average rate of randomly timed arrivals |
| `queries[].at_ms` | Arrivals at exact times; negative is before the migration |
| `queries[].duration_ms` | Measured on the shadow when omitted |
| `queries[].distribution` | `fixed` or `exponential` |

### What sampling does to production

It opens one connection, sets it to read-only, and reads `pg_stat_statements`
twice and `pg_stat_activity` with `pg_locks` once a second. It needs the
`pg_stat_statements` extension and a role with `pg_read_all_stats`:

```sql
CREATE ROLE blastradius LOGIN PASSWORD '...' IN ROLE pg_read_all_stats;
```

Queries are saved with `$1` in place of constants, so the file holds no customer
data. Long transactions are saved as the locks they hold, not as SQL. That
includes sessions left idle in a transaction, which statistics never show.

### Transactions and timeouts

By default each file runs in one transaction. Use `--autocommit` if your
migration tool commits after each statement. A `CONCURRENTLY` statement needs its
own file or `--autocommit`, just as it does in PostgreSQL.

`--lock-timeout-ms`, `--retries` and `--retry-delay-ms` show what the migration
would do if your migration tool were set up that way. blastradius never runs it
on your production database.

### The shadow server

A migration that creates roles or tablespaces, or that connects elsewhere,
reaches beyond the clone. Use a shadow server you can afford to lose. If a run
is killed outright, a database named `blastradius_...` may be left to drop.

## Limits (read these)

- Of the statements that cannot run inside a transaction, only `CREATE INDEX`,
  `DROP INDEX` and `REINDEX` with `CONCURRENTLY` are supported. Others, such as
  `VACUUM`, are rejected.
- `CONCURRENTLY` is assumed to wait for every open transaction. PostgreSQL skips
  some idle ones, so the real command may finish sooner.
- Only relation locks are modelled. Row locks and advisory locks are not.
- Competition for CPU and I/O is not modelled. Queries that slow each other down
  while a backlog is worked off make recovery slower than predicted.
- `connection_overhead_ms` decides how fast a busy pool recovers, and `sample`
  only sees the network. Raise it if your application does other work while it
  holds a connection.
- Sampling does not see which short statements share a transaction. Only
  transactions open for two seconds or more keep their locks together.
- Autovacuum and prepared transactions are not considered as blockers.
- It predicts stalls, not broken queries. If you drop a column that is still in
  use, `verify` shows failures that `check` does not.
- `pg_locks` does not show the order in which one statement takes several
  locks. blastradius assumes strongest first.
- Foreign key checks are accounted for in `$1` queries, but triggers you wrote
  yourself are not. Queries given with real values have no such gap.
- A prediction is only as good as the workload file. A report you leave out
  cannot block anything.

## How it works

```mermaid
flowchart LR
  A["migration.sql"] --> C
  W["workload.yaml<br/>(or sampled from production)"] --> C
  subgraph C["Python: capture"]
    S["shadow clone:<br/>run statements, record locks and durations"]
  end
  C --> E["Rust engine<br/>lock queue · pools · seeded runs"]
  E --> R(["report · safer plans · exit code"])
  E -.-> V["verify:<br/>same traffic on real PostgreSQL"]
```

Python captures and verifies; a deterministic Rust engine simulates. See
[docs/architecture.md](docs/architecture.md).

## Documentation

| | Document | What it covers |
|:-:|---|---|
| 🏗️ | [Architecture](docs/architecture.md) | How capture, the engine and `verify` fit together |
| 🐘 | [Mastodon trial](docs/mastodon.md) | The last 200 Mastodon migrations, and what they do not show |
| 📜 | [Changelog](CHANGELOG.md) | What changed in each release |

## Development

<details>
<summary><b>Build and test</b></summary>

```sh
docker compose up -d --wait
scripts/check.sh
```

This runs the linters and all tests, in parallel. `cargo test` and
`uv run pytest` work on their own too; tests that need PostgreSQL are skipped
unless `BLASTRADIUS_TEST_DSN` is set. Versions follow [SemVer](https://semver.org);
see the [changelog](CHANGELOG.md).

</details>

<div align="center">

<br />

**Built by [Raunak Saha](https://github.com/raunaksahahere)** · [Apache-2.0 License](LICENSE)

⭐ If blastradius saves you from an outage, a star on the repo goes a long way.

</div>
