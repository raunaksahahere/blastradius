"""Measure the locks and durations of a workload and a migration.

Locks are read from `pg_locks` after running each statement, never inferred
from its text. That covers foreign keys, indexes, partitions, triggers and
differences between PostgreSQL versions without special cases.
"""

import re
import statistics
import time
from typing import Any

import psycopg
from psycopg import Connection

from blastradius.errors import BlastRadiusError
from blastradius.scenario import Lock, QueryClass, Scenario, Step, Transaction
from blastradius.shadow import cloned_database
from blastradius.workload import Query, Workload

# Weakest first, as in the PostgreSQL documentation.
LOCK_MODES = [
    "AccessShareLock",
    "RowShareLock",
    "RowExclusiveLock",
    "ShareUpdateExclusiveLock",
    "ShareLock",
    "ShareRowExclusiveLock",
    "ExclusiveLock",
    "AccessExclusiveLock",
]
TIMING_RUNS = 3
MIN_WARMUP_MS = 1000

type Relations = dict[int, str]
type HeldLocks = set[tuple[int, str]]

_BEGIN = re.compile(r"(BEGIN|START\s+TRANSACTION)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_COMMIT = re.compile(r"(COMMIT|END)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_TRANSACTION_CONTROL = re.compile(
    r"(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT|PREPARE\s+TRANSACTION)\b", re.IGNORECASE
)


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
) -> Scenario:
    with (
        cloned_database(dsn) as clone,
        psycopg.connect(clone, autocommit=True, prepare_threshold=None) as connection,
    ):
        relations = _user_relations(connection)
        classes = [_capture_query(connection, query, relations) for query in workload.queries]
        transactions = _capture_migration(connection, migration, relations, lock_timeout_ms)
        deadlock_timeout = _setting_ms(connection, "deadlock_timeout")

    warmup = workload.warmup_ms
    if warmup is None:
        earliest = min((t for q in workload.queries for t in q.at_ms), default=0.0)
        longest = max((c["duration_ms"] for c in classes if c["rate_per_sec"]), default=0.0)
        warmup = max(MIN_WARMUP_MS, longest, -earliest)
    return {
        "pools": workload.pools,
        "classes": classes,
        "migration": transactions,
        "warmup_ms": warmup,
        "horizon_ms": workload.horizon_ms,
        "slo_ms": workload.slo_ms,
        "deadlock_timeout_ms": deadlock_timeout or 1000,
    }


def _scalar(connection: Connection[Any], query: str, *args: Any) -> Any:
    row = connection.execute(query, args).fetchone()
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
        SELECT c.oid, n.nspname || '.' || c.relname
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
    runs = 1 if query.duration_ms is not None else TIMING_RUNS
    timings = []
    try:
        for _ in range(runs):
            with connection.transaction(force_rollback=True):
                timings.append(_timed(connection, query.sql))
                held = _held_locks(connection, relations)
    except psycopg.Error as error:
        raise BlastRadiusError(f"query '{query.name}' failed on the shadow: {error}") from error
    measured = statistics.median(timings)
    return {
        "name": query.name,
        "pool": query.pool,
        "rate_per_sec": query.rate_per_sec,
        "at_ms": query.at_ms,
        "duration_ms": measured if query.duration_ms is None else query.duration_ms,
        "distribution": query.distribution,
        "locks": _as_locks(held, relations),
    }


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
