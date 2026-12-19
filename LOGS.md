# Work log

Where the project stands and what comes next. Update it at the end of each session.

## Status on 2026-12-19

- Last release: **v0.1.1**, on https://github.com/raunaksahahere/blastradius (public).
- Goal: a tool for real production use, not a hackathon demo.

## Done

### v0.0.1
- [x] Rust simulator of the PostgreSQL lock queue, pools, `lock_timeout`, deadlocks
- [x] `check`, `simulate` and `verify` commands, CI budget with `--max-stall-ms`

### v0.0.2
- [x] `sample`: workload file from a live database, read-only
- [x] Queries with `$1` placeholders, and entries given as locks

### v0.0.3
- [x] `CREATE INDEX`, `DROP INDEX` and `REINDEX` with `CONCURRENTLY`
- [x] Retries after `lock_timeout`
- [x] Random lock traffic compared step by step with a real server

### v0.1.0
- [x] Safer ways to run a migration, each with its own prediction
- [x] Advice for statements that were slow while blocking queries
- [x] `--format markdown`, several migration files, `-` for standard input
- [x] Temporary databases are dropped on Ctrl-C and SIGTERM
- [x] Stall no longer counts a request's own running time
- [x] Sampled long transactions get their own pool (they caused false stalls)
- [x] Release workflow file
- [x] `scripts/check.sh` runs every check in parallel
- [x] README covers the new features and their limits

### v0.1.1
- [x] Public repository, CI passing on Linux, Windows and macOS
- [x] Installers built by GitHub Actions: `.deb`, setup `.exe` and `.pkg`
- [x] Fixes for Windows: `verify`, file encoding, redirected output

Last test run: lint, types, 21 Rust tests, the conformance test and 81 Python
tests pass on PostgreSQL 14, 15, 16, 17 and 18.

Live `pgbench` run (sampled, predicted, then migrated for real):

|                   | predicted | measured |
|-------------------|-----------|----------|
| migration time    | 3.5s      | 3.5s     |
| longest delay     | 3.5s      | 3.7s     |
| stall             | 3.5s      | 3.9s     |
| impacted requests | 2509      | 2803     |

## To do

- [ ] Sign the Windows and macOS installers (needs paid certificates)
- [ ] Model the time a connection is held beyond query execution. This is the gap in
      the `pgbench` numbers above
- [ ] Autovacuum and prepared transactions as blockers
- [ ] `DETACH PARTITION ... CONCURRENTLY`
- [ ] Try it on a real application's database and migrations

## Running the checks

```sh
docker compose up -d --wait
scripts/check.sh
```

For another server version, set `POSTGRES_VERSION` (such as `14-alpine`) and
`POSTGRES_PORT`, give it its own name with `docker compose -p NAME`, and pass its
DSN to `scripts/check.sh`.
