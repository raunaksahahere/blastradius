# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
versions follow [Semantic Versioning](https://semver.org/). Until 1.0, any
release may change the command line and the file formats.

## [Unreleased]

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
