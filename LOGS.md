# Work log

Where the project stands and what comes next. Update it at the end of each session.

## Status on 2026-12-19 (paused)

- Last release: **v0.0.3**, tagged locally. Nothing has been pushed; there is no remote.
- **v0.1.0 is in progress**, committed as work in progress and not tagged.
- Goal: a tool for real production use, not a hackathon demo.
- Commits are authored by raunaksahahere only, with no AI attribution.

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

### v0.1.0 so far (code written)
- [x] Safer ways to run a migration, each with its own prediction
- [x] Advice for statements that were slow while blocking queries
- [x] `--format markdown`, several migration files, `-` for standard input
- [x] Temporary databases are dropped on Ctrl-C and SIGTERM
- [x] Stall no longer counts a request's own running time
- [x] Sampled long transactions get their own pool (they caused false stalls)
- [x] Release workflow file (never run, needs GitHub)

Last test run, on this code: 21 Rust tests, the conformance test and 81 Python
tests pass on PostgreSQL 14, 15, 16, 17 and 18. Type checks pass. **Lint fails**,
see below.

## To do

### Finish v0.1.0
- [ ] Fix the lint error: unused `role` in `_transaction_entries`,
      `python/blastradius/sample.py:283`. Transactions no longer need grouping by role.
- [ ] Repeat the live `pgbench` run. The last one was stopped during `verify`.
      An earlier run, before the pool fix, gave:

      |                | predicted | measured |
      |----------------|-----------|----------|
      | migration time | 9.1s      | 9.2s     |
      | longest delay  | 9.1s      | 9.8s     |
      | stall          | 9.2s      | 10.4s    |

- [ ] Update `README.md`: the sample output is from v0.0.1, and the new options,
      advice and Markdown report are missing.
- [ ] Add two limitations to `README.md`: network and driver time is not
      modelled, so recovery is underestimated; short transactions with several
      statements are sampled as separate statements.
- [ ] Run all checks, check the release date in `CHANGELOG.md`, commit, tag v0.1.0.

### Later
- [ ] Publish to GitHub and see CI and the release workflow run (ask first)
- [ ] Model the time a connection is held beyond query execution
- [ ] Autovacuum and prepared transactions as blockers
- [ ] `DETACH PARTITION ... CONCURRENTLY`
- [ ] Try it on a real application's database and migrations

## Running the checks

```sh
docker compose up -d --wait
export BLASTRADIUS_TEST_DSN=postgresql://postgres:postgres@127.0.0.1:54329/postgres

cargo fmt --all --check && cargo clippy --workspace --all-targets -- -D warnings
cargo test -p blastradius-core
uv run ruff format --check && uv run ruff check && uv run mypy
uv run pytest
```

For another server version, set `POSTGRES_VERSION` (such as `14-alpine`) and
`POSTGRES_PORT`, and give it its own name with `docker compose -p NAME`.
