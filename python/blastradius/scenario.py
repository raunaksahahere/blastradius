"""Typed access to the Rust engine.

A scenario is the portable result of a capture: everything the simulator needs,
with no database. These types mirror `crates/core/src/model.rs`.
"""

import json
from typing import Any, Literal, NotRequired, TypedDict, cast

from blastradius import _core
from blastradius.errors import BlastRadiusError


class Lock(TypedDict):
    relation: str
    mode: str


class QueryClass(TypedDict):
    name: str
    pool: str
    rate_per_sec: float
    at_ms: list[float]
    duration_ms: float
    distribution: str
    locks: list[Lock]


class Lockers(TypedDict):
    lockers: str


class Step(TypedDict):
    label: str
    locks: list[Lock]
    duration_ms: float
    lock_timeout_ms: NotRequired[float | None]
    wait_for: NotRequired[Lockers | Literal["transactions"] | None]


class Transaction(TypedDict):
    steps: list[Step]


class Retry(TypedDict):
    attempts: int
    delay_ms: float


FORMAT = 1


class Scenario(TypedDict):
    format: int
    pools: dict[str, int]
    classes: list[QueryClass]
    migration: list[Transaction]
    warmup_ms: float
    horizon_ms: float
    slo_ms: float
    deadlock_timeout_ms: float
    retry: Retry | None
    connection_overhead_ms: NotRequired[float]


# "class" is a keyword, hence the functional syntax.
Arrival = TypedDict("Arrival", {"class": int, "at_ms": float, "duration_ms": float})
Record = TypedDict(
    "Record",
    {"class": int, "arrival_ms": float, "finish_ms": float, "nominal_ms": float, "ok": bool},
)
ClassImpact = TypedDict(
    "ClassImpact",
    {"class": int, "total": int, "impacted": int, "failed": int, "max_delay_ms": float},
)


class Summary(TypedDict):
    total: int
    impacted: int
    failed: int
    stall_ms: float
    stall_start_ms: float
    stall_end_ms: float
    max_delay_ms: float
    classes: list[ClassImpact]
    timeline: list[int]
    timeline_span_ms: tuple[float, float]


class Wait(TypedDict):
    step: str
    lock: Lock | None
    waited_ms: float
    blockers: list[str]


class MigrationReport(TypedDict):
    outcome: str
    duration_ms: float
    retries: int
    waits: list[Wait]


class Simulation(TypedDict):
    seed: int
    summary: Summary
    migration: MigrationReport
    pool_exhausted_ms: dict[str, float]
    truncated: bool


class Percentiles(TypedDict):
    p50: float
    p95: float
    max: float


class Hold(TypedDict):
    transaction: int
    step: int
    relation: str
    mode: str
    held_ms: float
    blocks: list[str]


class MonteCarlo(TypedDict):
    first_seed: int
    holds: list[Hold]
    max_delay_ms: Percentiles
    runs: int
    stall_ms: Percentiles
    impacted: Percentiles
    failed: Percentiles
    migration_failures: int
    migration_ms: Percentiles
    worst: Simulation
    baseline_impacted: int


def _call(function: Any, *args: Any) -> Any:
    try:
        return json.loads(function(*args))
    except ValueError as error:
        raise BlastRadiusError(f"invalid scenario: {error}") from error


def schedule(scenario: Scenario, seed: int) -> list[Arrival]:
    return cast(list[Arrival], _call(_core.schedule, json.dumps(scenario), seed))


def simulate(scenario: Scenario, seed: int) -> Simulation:
    return cast(Simulation, _call(_core.simulate, json.dumps(scenario), seed))


def monte_carlo(scenario: Scenario, seed: int, runs: int) -> MonteCarlo:
    return cast(MonteCarlo, _call(_core.monte_carlo, json.dumps(scenario), seed, runs))


def summarize(records: list[Record], classes: int, slo_ms: float) -> Summary:
    return cast(Summary, _call(_core.summarize, json.dumps(records), classes, slo_ms))


def with_lock_timeout(scenario: Scenario, lock_timeout_ms: float) -> Scenario:
    """What if the migration ran with this `lock_timeout`?"""
    migration: list[Transaction] = [
        {"steps": [{**step, "lock_timeout_ms": lock_timeout_ms} for step in transaction["steps"]]}
        for transaction in scenario["migration"]
    ]
    return {**scenario, "migration": migration}


def without_queries(scenario: Scenario, names: set[str]) -> Scenario:
    """What if these were not running?"""
    classes = [c for c in scenario["classes"] if c["name"] not in names]
    return {**scenario, "classes": classes}
