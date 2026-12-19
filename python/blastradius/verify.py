"""Run the predicted scenario for real and measure what happens.

The verifier replays the exact arrivals the simulator used, against a real
PostgreSQL clone, while the real migration runs.
"""

import asyncio
import re
import time
from collections import defaultdict
from dataclasses import dataclass

import psycopg
from psycopg import AsyncConnection

from blastradius.capture import Capture
from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch
from blastradius.scenario import Arrival, Record, Summary, schedule, summarize
from blastradius.shadow import cloned_database

CALIBRATION_REQUESTS = 600
CALIBRATION_MAX_MS = 50


@dataclass(frozen=True)
class Measurement:
    summary: Summary
    migration_outcome: str
    migration_ms: float
    connection_overhead_ms: float
    """What the replay itself adds to each query, measured before the migration."""


def measure(
    dsn: str,
    captured: Capture,
    migration: list[Batch],
    seed: int,
    lock_timeout_ms: float | None = None,
) -> Measurement:
    for query in captured.queries:
        if query.executable and query.distribution != "fixed":
            raise BlastRadiusError(
                f"query '{query.name}': only fixed durations can be verified, because real SQL "
                "does not follow the sampled ones"
            )
    with cloned_database(dsn) as clone:
        replay = _Replay(captured, migration, lock_timeout_ms)
        try:
            # psycopg does not support the default event loop on Windows.
            return asyncio.run(
                replay.run(clone, schedule(captured.scenario, seed)),
                loop_factory=asyncio.SelectorEventLoop,
            )
        except psycopg.OperationalError as error:
            raise BlastRadiusError(f"verification could not run: {error}") from error


class _Replay:
    def __init__(
        self, captured: Capture, migration: list[Batch], lock_timeout_ms: float | None
    ) -> None:
        self.queries = captured.queries
        self.scenario = captured.scenario
        self.migration = migration
        self.lock_timeout_ms = lock_timeout_ms
        self.lockable: set[str] = set()
        self.origin = 0.0

    def now_ms(self) -> float:
        """Milliseconds since the migration started, like the simulator's clock."""
        return (time.perf_counter() - self.origin) * 1000

    async def sleep_until(self, at_ms: float) -> None:
        await asyncio.sleep(max(0.0, at_ms - self.now_ms()) / 1000)

    async def run(self, dsn: str, arrivals: list[Arrival]) -> Measurement:
        connections: list[AsyncConnection] = []

        async def connect() -> AsyncConnection:
            connection = await AsyncConnection.connect(dsn, autocommit=True, prepare_threshold=None)
            connections.append(connection)
            return connection

        try:
            pools: dict[str, asyncio.Queue[AsyncConnection]] = {}
            for name, size in self.scenario["pools"].items():
                pools[name] = asyncio.Queue()
                for _ in range(size):
                    pools[name].put_nowait(await connect())
            migrator = await connect()
            rows = await migrator.execute(
                """
                SELECT format('%I.%I', n.nspname, c.relname)
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p', 'v')
                """
            )
            self.lockable = {name for (name,) in await rows.fetchall()}
            if self.lock_timeout_ms is not None:
                await migrator.execute(
                    "SELECT set_config('lock_timeout', %s, false)",
                    [f"{round(self.lock_timeout_ms)}ms"],
                )
            overhead_ms = await self._overhead(pools, arrivals)
            lead_ms = max(0.0, -arrivals[0]["at_ms"]) if arrivals else 0.0
            self.origin = time.perf_counter() + lead_ms / 1000
            async with asyncio.TaskGroup() as group:
                migration = group.create_task(self._migrate(migrator))
                requests = []
                for arrival in arrivals:
                    await self.sleep_until(arrival["at_ms"])
                    pool = pools[self.queries[arrival["class"]].pool]
                    requests.append(group.create_task(self._request(pool, arrival)))
        finally:
            for connection in connections:
                await connection.close()
        outcome, duration = migration.result()
        records = [request.result() for request in requests]
        summary = summarize(records, len(self.queries), self.scenario["slo_ms"])
        return Measurement(summary, outcome, duration, overhead_ms)

    async def _overhead(
        self, pools: dict[str, asyncio.Queue[AsyncConnection]], arrivals: list[Arrival]
    ) -> float:
        """How long a request keeps its connection beyond the query, under full load.

        That is the state in which a backlog is worked off after a stall.
        """
        by_pool: dict[str, list[Arrival]] = defaultdict(list)
        for arrival in arrivals:
            if arrival["duration_ms"] <= CALIBRATION_MAX_MS:
                by_pool[self.queries[arrival["class"]].pool].append(arrival)
        if not by_pool:
            return 0.0
        name, quick = max(by_pool.items(), key=lambda item: len(item[1]))
        quick = [quick[i % len(quick)] for i in range(CALIBRATION_REQUESTS)]
        nominal_ms = sum(arrival["duration_ms"] for arrival in quick) / len(quick)
        started = time.perf_counter()
        await asyncio.gather(*(self._request(pools[name], arrival) for arrival in quick))
        elapsed_ms = (time.perf_counter() - started) * 1000
        return max(0.0, elapsed_ms * pools[name].qsize() / len(quick) - nominal_ms)

    def _sql(self, arrival: Arrival) -> str:
        query = self.queries[arrival["class"]]
        if query.executable:
            assert query.sql is not None
            return query.sql
        # Unknown parameters or only locks: hold the same locks for as long.
        # LOCK accepts tables and views; index locks always come with one.
        statements = ["BEGIN"]
        for lock in self.scenario["classes"][arrival["class"]]["locks"]:
            if lock["relation"] in self.lockable:
                mode = re.sub(r"(?<!^)(?=[A-Z])", " ", lock["mode"].removesuffix("Lock")).upper()
                statements.append(f"LOCK TABLE {lock['relation']} IN {mode} MODE")
        statements += [f"SELECT pg_sleep({arrival['duration_ms'] / 1000})", "COMMIT"]
        return "; ".join(statements)

    async def _request(self, pool: asyncio.Queue[AsyncConnection], arrival: Arrival) -> Record:
        connection = await pool.get()
        try:
            await connection.execute(self._sql(arrival).encode())
            ok = True
        except psycopg.Error:
            # An error is an outcome to count: the migration may have killed or
            # broken this query.
            ok = False
            await connection.rollback()
        finally:
            finished = self.now_ms()
            pool.put_nowait(connection)
        return {
            "class": arrival["class"],
            "arrival_ms": arrival["at_ms"],
            "finish_ms": finished,
            "nominal_ms": arrival["duration_ms"],
            "ok": ok,
        }

    async def _migrate(self, connection: AsyncConnection) -> tuple[str, float]:
        await self.sleep_until(0)
        outcome = "completed"
        try:
            for batch in self.migration:
                if batch.concurrent:
                    await connection.execute(batch.statements[0].encode())
                else:
                    await self._run_transaction(connection, batch.statements)
        except psycopg.errors.LockNotAvailable:
            outcome = "lock_timeout"
        except psycopg.errors.DeadlockDetected:
            outcome = "deadlock"
        except psycopg.Error as error:
            raise BlastRadiusError(f"migration failed during verification: {error}") from error
        return outcome, self.now_ms()

    async def _run_transaction(self, connection: AsyncConnection, statements: list[str]) -> None:
        retry = self.scenario["retry"]
        retries_left = retry["attempts"] if retry else 0
        while True:
            try:
                async with connection.transaction():
                    for statement in statements:
                        await connection.execute(statement.encode())
                return
            except psycopg.errors.LockNotAvailable:
                if retry is None or not retries_left:
                    raise
                retries_left -= 1
                await asyncio.sleep(retry["delay_ms"] / 1000)
