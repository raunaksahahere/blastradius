"""Measure the locks and durations of a workload and a migration.

Locks are read from `pg_locks` after running each statement, never inferred
from its text. That covers foreign keys, indexes, partitions, triggers and
differences between PostgreSQL versions without special cases.
"""

import statistics
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, get_args

import psycopg
from psycopg import Connection

from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch, one_line
from blastradius.scenario import FORMAT, Lock, QueryClass, Retry, Scenario, Step, Transaction
from blastradius.shadow import cloned_database
from blastradius.sqlsplit import parameter_count
from blastradius.workload import LockMode, Query, Workload

LOCK_MODES = get_args(LockMode)
TIMING_RUNS = 3
MIN_WARMUP_MS = 1000

type Relations = dict[int, str]
type HeldLocks = set[tuple[int, str]]


class QueryFailed(BlastRadiusError):
    pass


@dataclass(frozen=True)
class Capture:
    scenario: Scenario
    queries: list[Query]
    """The queries in the scenario, in the order of its classes."""
    skipped: dict[str, str]
    """Reasons by name, for sampled queries the shadow could not plan."""


def capture(
    dsn: str,
    workload: Workload,
    migration: list[Batch],
    lock_timeout_ms: float | None = None,
    retry: Retry | None = None,
) -> Capture:
    with (
        cloned_database(dsn) as clone,
        psycopg.connect(clone, autocommit=True, prepare_threshold=None) as connection,
    ):
        relations = _user_relations(connection)
        classes: list[QueryClass] = []
        queries: list[Query] = []
        skipped: dict[str, str] = {}
        for query in workload.queries:
            try:
                classes.append(_capture_query(connection, query, relations))
                queries.append(query)
            except QueryFailed as error:
                # Not all normalised SQL from pg_stat_statements is valid SQL.
                if query.executable or query.locks is not None:
                    raise
                skipped[query.name] = str(error)
        transactions = _capture_migration(connection, clone, migration, relations, lock_timeout_ms)
        deadlock_timeout = _setting_ms(connection, "deadlock_timeout")

    warmup = workload.warmup_ms
    if warmup is None:
        earliest = min((t for q in queries for t in q.at_ms), default=0.0)
        longest = max(
            (
                c["duration_ms"] * (5 if c["distribution"] == "exponential" else 1)
                for c in classes
                if c["rate_per_sec"]
            ),
            default=0.0,
        )
        warmup = max(MIN_WARMUP_MS, longest, -earliest)
    scenario: Scenario = {
        "format": FORMAT,
        "pools": workload.pools,
        "classes": classes,
        "migration": transactions,
        "warmup_ms": warmup,
        "horizon_ms": workload.horizon_ms,
        "slo_ms": workload.slo_ms,
        "deadlock_timeout_ms": deadlock_timeout or 1000,
        "retry": retry,
        "connection_overhead_ms": workload.connection_overhead_ms,
    }
    return Capture(scenario, queries, skipped)


def _scalar(connection: Connection[Any], query: str, *args: Any) -> Any:
    row = connection.execute(query.encode(), args or None).fetchone()
    assert row is not None
    return row[0]


def _setting_ms(connection: Connection[Any], name: str) -> float:
    # pg_settings reports both settings used here in milliseconds.
    return float(_scalar(connection, "SELECT setting FROM pg_settings WHERE name = %s", name))


def _user_relations(connection: Connection[Any]) -> Relations:
    """Relations that exist before the migration.

    Keyed by OID so that renames and drops still resolve to the name the
    workload knows. Anything created later has no traffic and is ignored.
    """
    rows = connection.execute(
        """
        SELECT c.oid, format('%I.%I', n.nspname, c.relname)
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
        """
    )
    return {oid: name for oid, name in rows}


def _held_locks(
    connection: Connection[Any], relations: Relations, pid: int | None = None
) -> HeldLocks:
    """Relation locks of this session, or of another one."""
    rows = connection.execute(
        """
        SELECT relation, mode FROM pg_locks
        WHERE pid = coalesce(%s, pg_backend_pid()) AND locktype = 'relation' AND granted
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
        """,
        [pid],
    )
    return {(oid, mode) for oid, mode in rows if oid in relations}


def _as_locks(held: HeldLocks, relations: Relations) -> list[Lock]:
    """Strongest first.

    pg_locks does not record acquisition order. This choice is deterministic
    and assumes the worst: the most disruptive lock is held while waiting for
    the others.
    """
    ordered = sorted(held, key=lambda lock: (-LOCK_MODES.index(lock[1]), lock[0]))
    return [{"relation": relations[oid], "mode": mode} for oid, mode in ordered]


def _timed(connection: Connection[Any], statement: str) -> float:
    start = time.perf_counter()
    connection.execute(statement.encode())
    return (time.perf_counter() - start) * 1000


def _capture_query(connection: Connection[Any], query: Query, relations: Relations) -> QueryClass:
    try:
        if query.locks is not None:
            locks, measured = _declared_locks(query, relations), 0.0
        elif query.executable:
            locks, measured = _executed_locks(connection, query, relations)
        else:
            locks, measured = _planned_locks(connection, query, relations), 0.0
    except psycopg.Error as error:
        raise QueryFailed(f"query '{query.name}' failed on the shadow: {error}") from error
    return {
        "name": query.name,
        "pool": query.pool,
        "rate_per_sec": query.rate_per_sec,
        "at_ms": query.at_ms,
        "duration_ms": measured if query.duration_ms is None else query.duration_ms,
        "distribution": query.distribution,
        "locks": locks,
    }


def _declared_locks(query: Query, relations: Relations) -> list[Lock]:
    assert query.locks is not None
    oids = {name: oid for oid, name in relations.items()}
    if unknown := query.locks.keys() - oids.keys():
        raise QueryFailed(
            f"query '{query.name}' locks {', '.join(sorted(unknown))}, which the shadow does not "
            "have (names need a schema, as in public.orders)"
        )
    held: HeldLocks = {(oids[name], mode) for name, modes in query.locks.items() for mode in modes}
    return _as_locks(held, relations)


def _executed_locks(
    connection: Connection[Any], query: Query, relations: Relations
) -> tuple[list[Lock], float]:
    assert query.sql is not None
    timings = []
    for _ in range(1 if query.duration_ms is not None else TIMING_RUNS):
        with connection.transaction(force_rollback=True):
            timings.append(_timed(connection, query.sql))
            held = _held_locks(connection, relations)
    return _as_locks(held, relations), statistics.median(timings)


def _planned_locks(connection: Connection[Any], query: Query, relations: Relations) -> list[Lock]:
    """Locks of a statement whose parameter values are unknown.

    Planning takes the same locks as running, except for those taken by
    foreign key checks, which are added here, and by user-defined triggers.
    """
    assert query.sql is not None
    arguments = ", ".join(["NULL"] * parameter_count(query.sql))
    try:
        with connection.transaction(force_rollback=True):
            # A custom plan would see the NULLs and optimise the tables away.
            connection.execute("SET LOCAL plan_cache_mode = force_generic_plan")
            connection.execute(b"PREPARE blastradius AS " + query.sql.encode())
            plan = _scalar(connection, f"EXPLAIN (FORMAT JSON) EXECUTE blastradius ({arguments})")
            held = _held_locks(connection, relations)
            held |= _foreign_key_locks(connection, held, set(_operations(plan)))
    finally:
        connection.execute("DEALLOCATE ALL")
    return _as_locks({lock for lock in held if lock[0] in relations}, relations)


def _operations(plan: Any) -> Iterator[str]:
    """Insert, Update, Delete or Merge, wherever they occur in a JSON plan."""
    if isinstance(plan, list):
        for item in plan:
            yield from _operations(item)
    elif isinstance(plan, dict):
        if "Operation" in plan:
            yield plan["Operation"]
        for value in plan.values():
            yield from _operations(value)


def _foreign_key_locks(
    connection: Connection[Any], held: HeldLocks, operations: set[str]
) -> HeldLocks:
    """Updates are assumed to change the referencing columns but not the referenced ones."""
    written = {oid for oid, mode in held if mode == "RowExclusiveLock"}
    keys = connection.execute(
        "SELECT conrelid, confrelid, confdeltype::text FROM pg_constraint WHERE contype = 'f'"
    ).fetchall()
    locks: HeldLocks = set()
    if operations & {"Insert", "Update", "Merge"}:
        locks |= {(parent, "RowShareLock") for child, parent, _ in keys if child in written}
    if operations & {"Delete", "Merge"}:
        pending, seen = list(written), set(written)
        while pending:
            deleted_from = pending.pop()
            for child, parent, on_delete in keys:
                if parent != deleted_from:
                    continue
                cascades = on_delete in "cnd"  # cascade, set null, set default
                locks.add((child, "RowExclusiveLock" if cascades else "RowShareLock"))
                if on_delete == "c" and child not in seen:
                    seen.add(child)
                    pending.append(child)
    return locks


def _capture_migration(
    connection: Connection[Any],
    clone: str,
    migration: list[Batch],
    relations: Relations,
    lock_timeout_ms: float | None,
) -> list[Transaction]:
    if lock_timeout_ms is not None:
        set_lock_timeout(connection, lock_timeout_ms)
    transactions: list[Transaction] = []
    for batch in migration:
        try:
            if batch.concurrent:
                steps = _capture_concurrent(connection, clone, batch.statements[0], relations)
            else:
                steps = _capture_transaction(connection, batch.statements, relations)
        except psycopg.errors.ActiveSqlTransaction as error:
            raise BlastRadiusError(
                f"a statement cannot run inside a transaction and is not supported: {error}"
            ) from error
        except psycopg.Error as error:
            raise BlastRadiusError(f"the migration failed on the shadow: {error}") from error
        transactions.append({"steps": steps})
    return transactions


def _capture_transaction(
    connection: Connection[Any], statements: list[str], relations: Relations
) -> list[Step]:
    steps: list[Step] = []
    with connection.transaction():
        held: HeldLocks = set()
        for statement in statements:
            # Read first: the script may change lock_timeout as it goes.
            timeout = _setting_ms(connection, "lock_timeout")
            duration = _timed(connection, statement)
            now_held = _held_locks(connection, relations)
            steps.append(
                {
                    "label": one_line(statement),
                    "locks": _as_locks(now_held - held, relations),
                    "duration_ms": duration,
                    "lock_timeout_ms": timeout or None,
                }
            )
            held = now_held
        commit_started = time.perf_counter()
    commit_ms = (time.perf_counter() - commit_started) * 1000
    steps.append({"label": "COMMIT", "locks": [], "duration_ms": commit_ms})
    return steps


def _capture_concurrent(
    connection: Connection[Any], clone: str, statement: str, relations: Relations
) -> list[Step]:
    """Capture a command that commits as it goes, leaving no locks to read afterwards.

    All of them wait for older transactions to end. A bystander transaction
    makes that wait happen, and the locks are read while it lasts.
    """
    drops = statement.split(None, 1)[0].upper() == "DROP"
    timeout = _setting_ms(connection, "lock_timeout")
    set_lock_timeout(connection, 0)  # the bystander must not trigger it
    errors: list[Exception] = []
    finished_at = 0.0

    def run() -> None:
        nonlocal finished_at
        try:
            connection.execute(statement.encode())
        except Exception as error:
            errors.append(error)
        finished_at = time.perf_counter()

    worker = threading.Thread(target=run)
    with psycopg.connect(clone) as bystander:
        bystander.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        # The snapshot stops all of them except DROP INDEX, which only waits for
        # users of the table. Locking every table could exhaust the lock table.
        tables = _scalar(
            bystander,
            """
            SELECT string_agg(DISTINCT format('%%I.%%I', n.nspname, t.relname), ', ')
            FROM pg_index x
            JOIN pg_class i ON i.oid = x.indexrelid
            JOIN pg_class t ON t.oid = x.indrelid
            JOIN pg_namespace n ON n.oid = t.relnamespace
            WHERE n.nspname NOT LIKE 'pg\\_%%' AND strpos(lower(%s), lower(i.relname)) > 0
            """,
            statement,
        )
        if drops and tables:
            bystander.execute(f"LOCK TABLE {tables} IN ACCESS SHARE MODE".encode())
        pid = connection.info.backend_pid
        started = time.perf_counter()
        worker.start()
        while worker.is_alive() and not _is_waiting(bystander, pid):
            time.sleep(0.001)
        paused = time.perf_counter()
        held = _held_locks(bystander, relations, pid)
        resumed = time.perf_counter()
        bystander.rollback()
        worker.join()
    if errors:
        raise errors[0]
    set_lock_timeout(connection, timeout)

    step: Step = {
        "label": one_line(statement),
        "locks": _as_locks(held, relations),
        "duration_ms": max(0.0, paused - started + finished_at - resumed) * 1000,
        "lock_timeout_ms": timeout or None,
        # See DefineIndex, index_drop and ReindexRelationConcurrently.
        "wait_for": {"lockers": "AccessExclusiveLock" if drops else "ShareLock"},
    }
    if drops:
        return [step]
    return [step, {**step, "locks": [], "duration_ms": 0, "wait_for": "transactions"}]


def _is_waiting(connection: Connection[Any], pid: int) -> bool:
    return bool(
        _scalar(
            connection, "SELECT EXISTS (SELECT FROM pg_locks WHERE pid = %s AND NOT granted)", pid
        )
    )


def set_lock_timeout(connection: Connection[Any], milliseconds: float) -> None:
    connection.execute("SELECT set_config('lock_timeout', %s, false)", [f"{round(milliseconds)}ms"])
