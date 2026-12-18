"""The claim the project rests on: predictions match a real PostgreSQL server."""

import pytest
from blastradius.capture import capture
from blastradius.scenario import simulate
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
ADD_COLUMN = "ALTER TABLE orders ADD COLUMN note text"


@pytest.mark.parametrize(
    ("migration", "queries", "app_pool", "lock_timeout_ms", "outcome", "stall_ms"),
    [
        pytest.param(
            [ADD_COLUMN], [REPORT, *TRAFFIC], 60, None, "completed", 2000, id="lock-queue"
        ),
        pytest.param(
            [ADD_COLUMN], [REPORT, *TRAFFIC], 5, None, "completed", 2000, id="pool-exhaustion"
        ),
        pytest.param(
            [ADD_COLUMN], [REPORT, *TRAFFIC], 60, 800, "lock_timeout", 800, id="lock-timeout"
        ),
        pytest.param([ADD_COLUMN], SAMPLED, 60, None, "completed", 2000, id="sampled-workload"),
        pytest.param(
            ["LOCK TABLE orders IN SHARE MODE", "SELECT pg_sleep(1.5)"],
            TRAFFIC,
            60,
            None,
            "completed",
            1500,
            id="blocks-writes-only",
        ),
    ],
)
def test_prediction_matches_postgres(
    shadow: str,
    migration: list[str],
    queries: list[dict[str, object]],
    app_pool: int,
    lock_timeout_ms: float | None,
    outcome: str,
    stall_ms: float,
) -> None:
    workload = Workload.model_validate(
        {
            "pools": {"app": app_pool, "analytics": 1},
            "queries": queries,
            "slo_ms": 200,
            "horizon_ms": 3500,
        }
    )
    captured = capture(shadow, workload, [migration], lock_timeout_ms)
    predicted = simulate(captured.scenario, seed=1)
    measured = measure(shadow, captured, [migration], 1, lock_timeout_ms)
    p, m = predicted["summary"], measured.summary

    assert predicted["migration"]["outcome"] == measured.migration_outcome == outcome
    # Guards against both sides agreeing on "nothing happened".
    assert p["stall_ms"] == pytest.approx(stall_ms, abs=250)
    assert m["stall_ms"] == pytest.approx(p["stall_ms"], abs=200)
    assert m["max_delay_ms"] == pytest.approx(p["max_delay_ms"], abs=200)
    assert m["failed"] == p["failed"] == 0
    for a, b in zip(p["classes"], m["classes"], strict=True):
        assert b["total"] == a["total"]
        assert b["impacted"] == pytest.approx(a["impacted"], abs=3)
