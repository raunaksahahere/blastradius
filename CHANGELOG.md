# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
versions follow [Semantic Versioning](https://semver.org/). Until 1.0, any
release may change the command line and the file formats.

## [Unreleased]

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
