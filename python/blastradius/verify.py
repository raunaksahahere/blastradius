"""Run the predicted scenario for real and measure what happens.

The verifier replays the exact arrivals the simulator used, against a real
PostgreSQL clone, while the real migration runs.
"""

import asyncio
import time
from dataclasses import dataclass

import psycopg
from psycopg import AsyncConnection

from blastradius.errors import BlastRadiusError
from blastradius.scenario import Arrival, Record, Scenario, Summary, schedule, summarize
from blastradius.shadow import cloned_database
from blastradius.workload import Workload


@dataclass(frozen=True)
class Measurement:
    summary: Summary
    migration_outcome: str
    migration_ms: float


def measure(
    dsn: str,
    workload: Workload,
    migration: list[list[str]],
    scenario: Scenario,
    seed: int,
    lock_timeout_ms: float | None = None,
) -> Measurement:
    for query in workload.queries:
        if query.distribution != "fixed":
            raise BlastRadiusError(
                f"query '{query.name}': only fixed durations can be verified, because real SQL "
                "does not follow the sampled ones"
            )
    with cloned_database(dsn) as clone:
        replay = _Replay(workload, migration, scenario, lock_timeout_ms)
        try:
            return asyncio.run(replay.run(clone, schedule(scenario, seed)))
        except psycopg.OperationalError as error:
            raise BlastRadiusError(f"verification could not run: {error}") from error


class _Replay:
    def __init__(
        self,
        workload: Workload,
        migration: list[list[str]],
        scenario: Scenario,
        lock_timeout_ms: float | None,
    ) -> None:
        self.workload = workload
        self.migration = migration
        self.scenario = scenario
        self.lock_timeout_ms = lock_timeout_ms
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
            for name, size in self.workload.pools.items():
                pools[name] = asyncio.Queue()
                for _ in range(size):
                    pools[name].put_nowait(await connect())
            migrator = await connect()
            if self.lock_timeout_ms is not None:
                await migrator.execute(
                    "SELECT set_config('lock_timeout', %s, false)",
                    [f"{max(1, round(self.lock_timeout_ms))}ms"],
                )
            self.origin = time.perf_counter() + self.scenario["warmup_ms"] / 1000
            async with asyncio.TaskGroup() as group:
                migration = group.create_task(self._migrate(migrator))
                requests = []
                for arrival in arrivals:
                    await self.sleep_until(arrival["at_ms"])
                    pool = pools[self.workload.queries[arrival["class"]].pool]
                    requests.append(group.create_task(self._request(pool, arrival)))
        finally:
            for connection in connections:
                await connection.close()
        outcome, duration = migration.result()
        records = [request.result() for request in requests]
        summary = summarize(records, len(self.workload.queries), self.scenario["slo_ms"])
        return Measurement(summary, outcome, duration)

    async def _request(self, pool: asyncio.Queue[AsyncConnection], arrival: Arrival) -> Record:
        connection = await pool.get()
        try:
            await connection.execute(self.workload.queries[arrival["class"]].sql.encode())
            ok = True
        except psycopg.Error:
            # An error is an outcome to count: the migration may have killed or
            # broken this query.
            ok = False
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
            for statements in self.migration:
                async with connection.transaction():
                    for statement in statements:
                        await connection.execute(statement.encode())
        except psycopg.errors.LockNotAvailable:
            outcome = "lock_timeout"
        except psycopg.errors.DeadlockDetected:
            outcome = "deadlock"
        except psycopg.Error as error:
            raise BlastRadiusError(f"migration failed during verification: {error}") from error
        return outcome, self.now_ms()
