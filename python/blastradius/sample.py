"""Build a workload file by watching a live database.

Two sources, because neither is enough:

* `pg_stat_statements` knows every statement, but only once it has finished, and
  it does not know which transaction it belonged to.
* `pg_stat_activity` with `pg_locks` shows transactions in progress. The long
  ones, including those sitting idle, are what a migration gets stuck behind.

Everything here is read-only. Statements are stored as PostgreSQL normalises
them, with `$1` in place of constants, so no data leaves the server.
"""

import math
import re
import statistics
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import psycopg
import yaml
from psycopg import Connection, sql

from blastradius import __version__
from blastradius.errors import BlastRadiusError
from blastradius.migration import label
from blastradius.shadow import require_supported_version
from blastradius.sqlsplit import split_statements

POLL_SECONDS = 1.0
LONG_MS = 2000
"""Above this, use observed transactions instead of statement statistics."""

LONG_POOL = "long_transactions"

type StatementKey = tuple[str, int]
type Reporter = Callable[[str], None]

_SUPPORTED = re.compile(r"\(*\s*(SELECT|INSERT|UPDATE|DELETE|MERGE|WITH|TABLE|VALUES)\b", re.I)
_LOCKLESS = re.compile(
    r"(BEGIN|START|COMMIT|END|ROLLBACK|ABORT|SAVEPOINT|RELEASE|SET|RESET|SHOW|DISCARD|DEALLOCATE)\b",
    re.I,
)
_TARGET = re.compile(r"\b(?:FROM|INTO|UPDATE|TABLE)\s+(?:ONLY\s+)?([\w.\"]+)", re.I)
# Normalising replaces constants even where the grammar does not allow a
# parameter. These are equivalents that parse.
_REPAIRS = [
    (
        re.compile(r"\b(interval|date|time|timestamp|timestamptz|timetz)\s+(\$\d+)", re.IGNORECASE),
        r"\2::\1",
    ),
    (
        re.compile(r"\bextract\s*\(\s*(\$\d+)\s+from\b", re.IGNORECASE),
        r"date_part(\1::text,",
    ),
]


@dataclass(frozen=True)
class _Statement:
    role: str
    query: str
    calls: int
    total_ms: float


@dataclass
class _Transaction:
    age_ms: float = 0
    sightings: int = 0
    locks: set[tuple[str, str]] = field(default_factory=set)


def sample(dsn: str, seconds: float, limit: int, tell: Reporter) -> str:
    """Watch the database and return the text of a workload file."""
    try:
        with psycopg.connect(
            dsn, autocommit=True, application_name="blastradius", connect_timeout=10
        ) as connection:
            connection.execute("SET default_transaction_read_only = on")
            connection.execute("SET statement_timeout = '10s'")
            require_supported_version(connection)
            return _sample(connection, seconds, limit, tell)
    except psycopg.Error as error:
        raise BlastRadiusError(f"sampling failed: {error}") from error


def _sample(connection: Connection[Any], seconds: float, limit: int, tell: Reporter) -> str:
    schema = _statements_schema(connection)
    tell(f"watching {connection.info.dbname} for {seconds:.0f}s")
    before = _statements(connection, schema)
    started = time.monotonic()
    transactions: dict[tuple[int, Any], _Transaction] = {}
    connections: dict[str, int] = {}
    polls = 0
    while True:
        _poll(connection, transactions, connections)
        polls += 1
        remaining = started + seconds - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))
    elapsed = time.monotonic() - started
    after = _statements(connection, schema)

    entries = _statement_entries(before, after, elapsed, limit, tell)
    long_entries = _transaction_entries(transactions, polls)
    tell(f"found {len(long_entries)} kinds of long transaction")
    entries += long_entries
    if not entries:
        raise BlastRadiusError("no queries were observed; sample for longer or at a busier time")
    roles = {entry["pool"] for entry in entries} - {LONG_POOL}
    pools = {role: max(1, connections.get(role, 1)) for role in sorted(roles)}
    if long_entries:
        # Room for four standard deviations above the average number at once.
        average = sum(e["rate_per_sec"] * e["duration_ms"] / 1000 for e in long_entries)
        pools[LONG_POOL] = math.ceil(average + 4 * math.sqrt(average)) + 1
    document = yaml.dump(
        {
            "pools": pools,
            "connection_overhead_ms": _round_trip_ms(connection),
            "queries": entries,
        },
        Dumper=_Dumper,
        sort_keys=False,
        width=1000,
    )
    return (
        f"# Sampled by blastradius {__version__} over {elapsed:.0f}s.\n"
        "# Pools are database roles, sized by the most connections seen at once. Replace the\n"
        "# sizes with your real pool limits. Add anything that was not running at the time:\n"
        "# nightly reports, backups, batch jobs.\n"
        "# connection_overhead_ms is the network round trip from here. Raise it if your\n"
        "# application does other work while it holds a connection.\n"
        f"# {LONG_POOL} is not a real pool. It keeps those from crowding out other queries.\n"
        + document
    )


def _round_trip_ms(connection: Connection[Any]) -> float:
    """The least time a client needs per query beyond running it."""
    timings = []
    for _ in range(20):
        started = time.perf_counter()
        connection.execute("SELECT /* blastradius */ 1")
        timings.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(timings), 3)


def _statements_schema(connection: Connection[Any]) -> str:
    row = connection.execute(
        """
        SELECT /* blastradius */ n.nspname, pg_has_role('pg_read_all_stats', 'USAGE')
        FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = 'pg_stat_statements'
        """
    ).fetchone()
    if row is None:
        raise BlastRadiusError(
            "pg_stat_statements is not installed in this database. Add it to "
            "shared_preload_libraries, restart, and run CREATE EXTENSION pg_stat_statements."
        )
    if not row[1]:
        raise BlastRadiusError(
            "this role cannot see other roles' queries. Run: "
            f"GRANT pg_read_all_stats TO {connection.info.user}"
        )
    return str(row[0])


def _statements(connection: Connection[Any], schema: str) -> dict[StatementKey, _Statement]:
    rows = connection.execute(
        sql.SQL(
            """
            SELECT /* blastradius */ r.rolname, s.queryid, min(s.query),
                   sum(s.calls)::bigint, sum(s.total_exec_time)
            FROM {}.pg_stat_statements s JOIN pg_roles r ON r.oid = s.userid
            WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND s.query NOT LIKE '%/* blastradius */%'  -- this tool
              AND s.toplevel AND s.queryid IS NOT NULL AND s.query IS NOT NULL
            GROUP BY 1, 2
            """
        ).format(sql.Identifier(schema))
    )
    return {
        (role, queryid): _Statement(role, query, calls, total)
        for role, queryid, query, calls, total in rows
    }


def _poll(
    connection: Connection[Any],
    transactions: dict[tuple[int, Any], _Transaction],
    connections: dict[str, int],
) -> None:
    """Record every open transaction and the relations it has locked."""
    rows = connection.execute(
        """
        SELECT /* blastradius */ a.pid, a.usename, a.xact_start,
               extract(epoch FROM clock_timestamp() - a.xact_start)::float8 * 1000,
               coalesce(array_agg(DISTINCT ARRAY[format('%I.%I', n.nspname, c.relname), l.mode])
                        FILTER (WHERE c.oid IS NOT NULL), '{}')
        FROM pg_stat_activity a
        LEFT JOIN pg_locks l ON l.pid = a.pid AND l.locktype = 'relation' AND l.granted
                            AND l.database = a.datid
        LEFT JOIN (pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                   AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%')
               ON c.oid = l.relation
        WHERE a.datname = current_database() AND a.backend_type = 'client backend'
          AND a.pid <> pg_backend_pid()
        GROUP BY a.pid, a.usename, a.xact_start
        """
    ).fetchall()
    open_connections: dict[str, int] = defaultdict(int)
    for pid, role, started, age_ms, locks in rows:
        open_connections[role] += 1
        if started is None:
            continue
        transaction = transactions.setdefault((pid, started), _Transaction())
        transaction.age_ms = max(transaction.age_ms, age_ms)
        transaction.sightings += 1
        transaction.locks |= {(relation, mode) for relation, mode in locks}
    for role, count in open_connections.items():
        connections[role] = max(connections.get(role, 0), count)


def _statement_entries(
    before: dict[StatementKey, _Statement],
    after: dict[StatementKey, _Statement],
    elapsed: float,
    limit: int,
    tell: Reporter,
) -> list[dict[str, Any]]:
    observed: dict[StatementKey, tuple[int, float]] = {}
    for key, now in after.items():
        then = before.get(key)
        if then is None or then.calls > now.calls:  # new, or statistics were reset
            calls, total = now.calls, now.total_ms
        else:
            calls, total = now.calls - then.calls, now.total_ms - then.total_ms
        if calls > 0 and _SUPPORTED.match(now.query) and total / calls < LONG_MS:
            observed[key] = (calls, total)

    # The frequent ones decide how many requests stall, the heavy ones block.
    by_calls = sorted(observed, key=lambda k: observed[k][0], reverse=True)[:limit]
    by_time = sorted(observed, key=lambda k: observed[k][1], reverse=True)[:limit]
    kept = list(dict.fromkeys(by_calls + by_time))

    entries = []
    for key in kept:
        calls, total = observed[key]
        try:
            statements = split_statements(after[key].query)
        except BlastRadiusError:  # cut off at track_activity_query_size
            statements = []
        if len(statements) != 1:
            observed[key] = (0, 0)
            tell(f"left out a statement that could not be read: {label(after[key].query)}")
            continue
        entries.append(
            {
                "name": _name(statements[0], key[1]),
                "sql": _repair(statements[0]),
                "pool": after[key].role,
                "rate_per_sec": round(calls / elapsed, 4),
                "duration_ms": round(total / calls, 3),
            }
        )
    total_calls = sum(
        max(0, s.calls - (before[k].calls if k in before else 0))
        for k, s in after.items()
        if not _LOCKLESS.match(s.query)
    )
    kept_calls = sum(observed[key][0] for key in kept)
    if total_calls:
        tell(f"kept {len(entries)} statements, {kept_calls / total_calls:.0%} of relevant calls")
    return entries


def _repair(statement: str) -> str:
    for pattern, replacement in _REPAIRS:
        statement = pattern.sub(replacement, statement)
    return statement


def _transaction_entries(
    transactions: dict[tuple[int, Any], _Transaction], polls: int
) -> list[dict[str, Any]]:
    """Group long transactions that hold the same locks.

    By Little's law, rate = average number in progress / duration. This holds
    however little of an hour-long transaction the sample has seen.
    """
    groups: dict[frozenset[tuple[str, str]], list[_Transaction]] = defaultdict(list)
    for transaction in transactions.values():
        if transaction.age_ms >= LONG_MS and transaction.locks:
            groups[frozenset(transaction.locks)].append(transaction)
    entries = []
    for number, (held, members) in enumerate(groups.items(), start=1):
        duration_ms = max(t.age_ms for t in members)
        in_progress = sum(t.sightings for t in members) / polls
        locks: dict[str, list[str]] = {}
        for relation, mode in sorted(held):
            locks.setdefault(relation, []).append(mode)
        entries.append(
            {
                "name": f"long_transaction_{number}",
                "locks": locks,
                "pool": LONG_POOL,
                "rate_per_sec": round(in_progress / duration_ms * 1000, 8),
                "duration_ms": round(duration_ms),
            }
        )
    return entries


def _name(statement: str, queryid: int) -> str:
    verb = statement.lstrip("( \n").split(None, 1)[0].lower()
    target = _TARGET.search(statement)
    table = target.group(1).replace('"', "").rsplit(".", 1)[-1] if target else "query"
    return f"{verb}_{table}_{queryid & 0xFFFFFFFF:08x}"


class _Dumper(yaml.SafeDumper):
    """Writes multi-line SQL as readable blocks."""


def _represent_str(dumper: yaml.SafeDumper, text: str) -> yaml.ScalarNode:
    style = "|" if "\n" in text else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style=style)


_Dumper.add_representer(str, _represent_str)
