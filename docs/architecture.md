# Architecture

```
migration.sql ─┐                        ┌─> simulate (Rust) ──> prediction ─┐
               ├─> capture ─> scenario ─┤                                   ├─> comparison
workload.yaml ─┘   (clone)     (JSON)   └─> replay on a clone ─> measured ──┘
```

| Part | Where | Job |
|---|---|---|
| Lock table | `crates/core/src/locks.rs` | Conflict matrix and wait queue |
| Engine | `crates/core/src/engine.rs` | Event loop: pools, transactions, timeouts |
| Schedule | `crates/core/src/schedule.rs` | Seeded arrivals |
| Metrics | `crates/core/src/metrics.rs` | Stall, impacted requests, timeline |
| Bindings | `crates/python` | JSON in, JSON out |
| Capture | `python/blastradius/capture.py` | Locks and durations from a real server |
| Sample | `python/blastradius/sample.py` | Workload file from a live database |
| Verify | `python/blastradius/verify.py` | Replay against a real server |

## Decisions

**Locks are measured, not parsed.** Each statement runs on a clone and its locks
are read from `pg_locks`. Dropping a foreign key also locks the referenced
table, and inserts lock parent tables; measuring gets such cases right on every
server version. The cost is needing a shadow database.

**The queue rules come from PostgreSQL's source.** A request waits if it
conflicts with a held lock or with a request queued ahead of it. A transaction
that already holds a lock blocking someone in the queue goes ahead of them. On
release, the queue is scanned in order and compatible requests are granted.

**The queue is checked against PostgreSQL, not just against its documentation.**
`crates/core/tests/conformance.rs` runs random lock, cancel and rollback
operations through both and compares the full state after each step.

**`CONCURRENTLY` is captured by getting in its way.** These commands commit as they
go, so there is no moment at which their locks can be read from the same
session. They do wait for older transactions, so the capture opens one, reads
the locks while the command waits, and then lets it go.

**Runs are deterministic.** Time is integer microseconds, ties break by insertion
order, and the random generator is part of the codebase. A seed always gives the
same run, so any reported worst case can be reproduced.

**Simulated and measured runs share code.** Both use the same arrival schedule
and the same metrics function, so a difference between them is a difference in
lock behaviour, not in bookkeeping.

**Sampling uses two sources.** `pg_stat_statements` gives rates and durations but
only for finished statements, and does not group them into transactions. Open
transactions are polled instead, with the locks they hold. Their rate follows
from Little's law, the average number in progress divided by the duration, which
works even for a transaction far longer than the sample.

**Stall** is the total time during which at least one impacted request was held up,
not counting the time it would have taken anyway. A request is impacted if it failed or took more than `slo_ms` longer than
it would have without contention.

## Releasing

1. Set the version in `Cargo.toml`. The Python package reads it from there.
2. Run `cargo check && uv lock` to refresh both lock files.
3. Date the release in `CHANGELOG.md`.
4. Run the Release workflow by hand on GitHub to build and test the installers.
5. Commit, then `git tag -a vX.Y.Z -m vX.Y.Z` and push the tag. The workflow publishes it.
