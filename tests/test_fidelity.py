"""The claim the project rests on: predictions match a real PostgreSQL server."""

from dataclasses import dataclass

import pytest
from blastradius.capture import capture
from blastradius.migration import Batch
from blastradius.scenario import Retry, Scenario, simulate
from blastradius.verify import measure
from blastradius.workload import Workload

REPORT = {
    "name": "report",
    "sql": "SELECT count(*), pg_sleep(2.5) FROM orders",
    "pool": "analytics",
    "at_ms": [-500],
    "duration_ms": 2500,
}
TRAFFIC = [
    {
        "name": "write",
        "sql": "INSERT INTO orders (customer_id, total_cents) VALUES (1, 1)",
        "rate_per_sec": 20,
    },
    {"name": "read", "sql": "SELECT * FROM orders WHERE id = 5", "rate_per_sec": 30},
    {"name": "other", "sql": "SELECT * FROM products WHERE id = 5", "rate_per_sec": 30},
]
# The same load as `sample` would describe it: nothing here can be executed.
SAMPLED = [
    {
        "name": "long_transaction_1",
        "locks": {"public.orders": ["AccessShareLock"], "public.orders_pkey": ["AccessShareLock"]},
        "pool": "analytics",
        "at_ms": [-500],
        "duration_ms": 2500,
    },
    {
        "name": "write",
        "sql": "INSERT INTO orders (customer_id, total_cents) VALUES ($1, $2)",
        "rate_per_sec": 20,
        "duration_ms": 3,
    },
    {
        "name": "read",
        "sql": "SELECT * FROM products WHERE id = $1",
        "rate_per_sec": 30,
        "duration_ms": 5,
        "distribution": "exponential",
    },
]
ADD_COLUMN = Batch(["ALTER TABLE orders ADD COLUMN note text"])


@dataclass
class Case:
    migration: Batch
    queries: list[dict[str, object]]
    stall_ms: float
    migration_ms: float
    app_pool: int = 60
    lock_timeout_ms: float | None = None
    retry: Retry | None = None
    outcome: str = "completed"


CASES = {
    "lock-queue": Case(ADD_COLUMN, [REPORT, *TRAFFIC], 2000, 2000),
    "pool-exhaustion": Case(ADD_COLUMN, [REPORT, *TRAFFIC], 2000, 2000, app_pool=5),
    "lock-timeout": Case(
        ADD_COLUMN, [REPORT, *TRAFFIC], 800, 800, lock_timeout_ms=800, outcome="lock_timeout"
    ),
    # Attempts at 0, 900 and 1800 ms; the report ends at 2000.
    "retry": Case(
        ADD_COLUMN,
        [REPORT, *TRAFFIC],
        900,
        2000,
        lock_timeout_ms=400,
        retry={"attempts": 5, "delay_ms": 500},
    ),
    "sampled-workload": Case(ADD_COLUMN, SAMPLED, 2000, 2000),
    "blocks-writes-only": Case(
        Batch(["LOCK TABLE orders IN SHARE MODE", "SELECT pg_sleep(1.5)"]), TRAFFIC, 1500, 1500
    ),
    "concurrent-index": Case(
        Batch(["CREATE INDEX CONCURRENTLY ON orders (total_cents)"], concurrent=True),
        [REPORT, *TRAFFIC],
        0,
        2000,
    ),
}


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
def test_prediction_matches_postgres(shadow: str, case: Case) -> None:
    workload = Workload.model_validate(
        {
            "pools": {"app": case.app_pool, "analytics": 1},
            "queries": case.queries,
            "slo_ms": 200,
            "horizon_ms": 3500,
        }
    )
    captured = capture(shadow, workload, [case.migration], case.lock_timeout_ms, case.retry)
    measured = measure(shadow, captured, [case.migration], 1, case.lock_timeout_ms)
    scenario: Scenario = {
        **captured.scenario,
        "connection_overhead_ms": measured.connection_overhead_ms,
    }
    predicted = simulate(scenario, seed=1)
    p, m = predicted["summary"], measured.summary

    assert predicted["migration"]["outcome"] == measured.migration_outcome == case.outcome
    # The expected figures guard against both sides agreeing on nonsense.
    assert p["stall_ms"] == pytest.approx(case.stall_ms, abs=250)
    assert m["stall_ms"] == pytest.approx(p["stall_ms"], abs=200)
    assert predicted["migration"]["duration_ms"] == pytest.approx(case.migration_ms, abs=250)
    assert measured.migration_ms == pytest.approx(predicted["migration"]["duration_ms"], abs=200)
    assert m["max_delay_ms"] == pytest.approx(p["max_delay_ms"], abs=200)
    assert m["failed"] == p["failed"] == 0
    for a, b in zip(p["classes"], m["classes"], strict=True):
        assert b["total"] == a["total"]
        assert b["impacted"] == pytest.approx(a["impacted"], abs=3)
