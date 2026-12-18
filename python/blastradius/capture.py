"""Measure the locks and durations of a workload and a migration.

Locks are read from `pg_locks` after running each statement, never inferred
from its text. That covers foreign keys, indexes, partitions, triggers and
differences between PostgreSQL versions without special cases.
"""

import re
import statistics
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, get_args

import psycopg
from psycopg import Connection

from blastradius.errors import BlastRadiusError
from blastradius.scenario import Lock, QueryClass, Scenario, Step, Transaction
from blastradius.shadow import cloned_database
from blastradius.sqlsplit import parameter_count
from blastradius.workload import LockMode, Query, Workload

LOCK_MODES = get_args(LockMode)
TIMING_RUNS = 3
MIN_WARMUP_MS = 1000

type Relations = dict[int, str]
type HeldLocks = set[tuple[int, str]]

_BEGIN = re.compile(r"(BEGIN|START\s+TRANSACTION)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_COMMIT = re.compile(r"(COMMIT|END)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_TRANSACTION_CONTROL = re.compile(
    r"(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT|PREPARE\s+TRANSACTION)\b", re.IGNORECASE
)


class QueryFailed(BlastRadiusError):
    pass


@dataclass(frozen=True)
class Capture:
    scenario: Scenario
    queries: list[Query]
    """The queries in the scenario, in the order of its classes."""
    skipped: dict[str, str]
    """Reasons by name, for sampled queries the shadow could not plan."""


def group_transactions(statements: list[str], single_transaction: bool) -> list[list[str]]:
    """Decide which statements commit together.

    A BEGIN ... COMMIT around the whole script always means one transaction.
    """
    if not statements:
        raise BlastRadiusError("the migration contains no statements")
    if _BEGIN.fullmatch(statements[0]) and _COMMIT.fullmatch(statements[-1]):
        statements, single_transaction = statements[1:-1], True
    for statement in statements:
        if _TRANSACTION_CONTROL.match(statement):
            raise BlastRadiusError(
                f"'{label(statement)}': transaction control is only supported "
                "as a BEGIN ... COMMIT around the whole migration"
            )
    if single_transaction:
        return [statements] if statements else []
    return [[statement] for statement in statements]


def label(statement: str, width: int = 72) -> str:
    text = " ".join(statement.split())
    return text if len(text) <= width else text[: width - 1] + "…"


def capture(
    dsn: str,
    workload: Workload,
    migration: list[list[str]],
    lock_timeout_ms: float | None = None,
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
        transactions = _capture_migration(connection, migration, relations, lock_timeout_ms)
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
        "pools": workload.pools,
        "classes": classes,
        "migration": transactions,
        "warmup_ms": warmup,
        "horizon_ms": workload.horizon_ms,
        "slo_ms": workload.slo_ms,
        "deadlock_timeout_ms": deadlock_timeout or 1000,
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


def _held_locks(connection: Connection[Any], relations: Relations) -> HeldLocks:
    rows = connection.execute(
        """
        SELECT relation, mode FROM pg_locks
        WHERE pid = pg_backend_pid() AND locktype = 'relation' AND granted
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
        """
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
    migration: list[list[str]],
    relations: Relations,
    lock_timeout_ms: float | None,
) -> list[Transaction]:
    if lock_timeout_ms is not None:
        set_lock_timeout(connection, lock_timeout_ms)
    transactions: list[Transaction] = []
    for statements in migration:
        steps: list[Step] = []
        statement = ""
        try:
            with connection.transaction():
                held: HeldLocks = set()
                for statement in statements:
                    # Read first: the script may change lock_timeout as it goes.
                    timeout = _setting_ms(connection, "lock_timeout")
                    duration = _timed(connection, statement)
                    now_held = _held_locks(connection, relations)
                    steps.append(
                        {
                            "label": label(statement),
                            "locks": _as_locks(now_held - held, relations),
                            "duration_ms": duration,
                            "lock_timeout_ms": timeout or None,
                        }
                    )
                    held = now_held
                statement = "COMMIT"
                commit_started = time.perf_counter()
        except psycopg.errors.ActiveSqlTransaction as error:
            raise BlastRadiusError(
                f"'{label(statement)}' cannot run inside a transaction, so its locks cannot be "
                "captured. CONCURRENTLY operations are not supported yet."
            ) from error
        except psycopg.Error as error:
            raise BlastRadiusError(
                f"migration failed on the shadow at '{label(statement)}': {error}"
            ) from error
        commit_ms = (time.perf_counter() - commit_started) * 1000
        steps.append({"label": "COMMIT", "locks": [], "duration_ms": commit_ms})
        transactions.append({"steps": steps})
    return transactions


def set_lock_timeout(connection: Connection[Any], milliseconds: float) -> None:
    connection.execute(
        "SELECT set_config('lock_timeout', %s, false)", [f"{max(1, round(milliseconds))}ms"]
    )
