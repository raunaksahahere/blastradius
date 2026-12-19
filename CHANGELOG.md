# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
versions follow [Semantic Versioning](https://semver.org/). Until 1.0, any
release may change the command line and the file formats.

## [Unreleased]

## [0.2.0] - 2026-12-19

### Added

- `connection_overhead_ms` in workload files: how long a connection stays taken
  after each query. `sample` measures the network part of it.
- Results of running the last 200 migrations of Mastodon.

### Fixed

- Recovery after a stall was predicted too fast, because connections were
  assumed to be free the moment a query finished. `verify` now measures what its
  own client adds and includes it in the prediction.

## [0.1.1] - 2026-12-19

### Added

- Installers that need no Python: `.deb` for Linux, setup `.exe` for Windows and
  `.pkg` for macOS, each installed and tested before it is released.

### Fixed

- On Windows, `verify` failed to start, files were not read as UTF-8, and
  redirected output could fail.

## [0.1.0] - 2026-12-19

### Added

- Safer ways to run the same migration, each with its own prediction: with
  `lock_timeout` and retries, or while the blocking query is not running.
- Advice for statements that were slow on the shadow while blocking queries.
- List of the locks that block the workload, for how long, and what they block.
- `--format markdown` for pull request comments.
- Several migration files in one run, and `-` for standard input.
- Release workflow that builds wheels for Linux, macOS and Windows.

### Changed

- `--json` is now `--format json`.
- Stall no longer counts the time a held-up request would have taken anyway.

### Fixed

- Interrupting or terminating a run drops its temporary database.
- Capturing `CONCURRENTLY` commands no longer locks every table of the shadow,
  which could fail with thousands of tables.

## [0.0.3] - 2026-12-19

### Added

- `CREATE INDEX`, `DROP INDEX` and `REINDEX` with `CONCURRENTLY`, including the
  transactions they wait for.
- `--retries` and `--retry-delay-ms`: retry a transaction that hits
  `lock_timeout`, in predictions and in `verify`.
- Conformance test that runs random lock traffic through the simulator and a
  real server in lockstep.
- Predicted migration time.

### Changed

- Scenario files have a `format` version. Files saved by earlier releases must
  be captured again.
- Simulations use all CPU cores.

### Fixed

- Deadlocks that PostgreSQL detects without waiting for `deadlock_timeout` are
  now detected at once.

## [0.0.2] - 2026-12-19

### Added

- `sample`: write the workload file by watching a live database, read-only,
  including long and idle transactions.
- Queries with `$1` placeholders, whose locks come from planning, and entries
  given as `locks` instead of SQL.

### Changed

- Relation names in scenarios are quoted where SQL needs it. Scenario files from
  0.0.1 with such names must be captured again.
- Each query's warm-up is as long as that query needs, so a workload with an
  hour-long transaction no longer simulates an hour of everything else.
- PostgreSQL 14 or later is required, and checked.

## [0.0.1] - 2026-12-19

### Added

- Deterministic simulator of the PostgreSQL relation-lock queue, with
  connection pools, `lock_timeout` and deadlock detection.
- `check`: measure the locks of a migration and a workload on a disposable
  clone, then predict the stall over many simulated runs.
- `simulate`: re-run a saved scenario without a database, optionally with a
  different `lock_timeout`.
- `verify`: replay the predicted traffic and the migration on real PostgreSQL
  and compare.
- `--max-stall-ms` to fail a CI job when the predicted p95 stall is too long.
