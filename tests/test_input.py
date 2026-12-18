"""Validation of everything a user can get wrong without a database."""

from pathlib import Path

import pytest
from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch, plan_batches
from blastradius.scenario import Scenario, monte_carlo, simulate, with_lock_timeout
from blastradius.workload import load_workload

ROOT = Path(__file__).parent.parent


def test_example_workload_is_valid() -> None:
    workload = load_workload(ROOT / "examples/orders/workload.yaml")
    assert "checkout" in {q.name for q in workload.queries}


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("{name: a, sql: SELECT 1}", "needs rate_per_sec or at_ms"),
        ("{name: a, sql: SELECT 1; SELECT 2, rate_per_sec: 1}", "exactly one statement"),
        ("{name: a, sql: SELECT 1, rate_per_sec: 1, pool: x}", "undefined pool 'x'"),
        ("{name: a, sql: SELECT 1, rate_per_sec: -1}", "greater than or equal to 0"),
        ("{name: a, rate_per_sec: 1}", "either sql or locks"),
        ("{name: a, sql: SELECT $1, rate_per_sec: 1}", "needs duration_ms"),
        (
            "{name: a, locks: {public.t: [Share]}, rate_per_sec: 1, duration_ms: 1}",
            "AccessShareLock",
        ),
        ("{name: a, sql: SELECT 1, rate: 1}", "Extra inputs are not permitted"),
    ],
)
def test_bad_workload(tmp_path: Path, query: str, message: str) -> None:
    path = tmp_path / "workload.yaml"
    path.write_text(f"pools: {{app: 1}}\nqueries:\n  - {query}\n")
    with pytest.raises(BlastRadiusError, match=message):
        load_workload(path)


def test_batches() -> None:
    assert plan_batches(["A", "B"], True) == [Batch(["A", "B"])]
    assert plan_batches(["A", "B"], False) == [Batch(["A"]), Batch(["B"])]
    assert plan_batches(["begin", "A", "B", "Commit"], False) == [Batch(["A", "B"])]
    with pytest.raises(BlastRadiusError, match="transaction control"):
        plan_batches(["A", "COMMIT", "B"], True)
    with pytest.raises(BlastRadiusError, match="no statements"):
        plan_batches([], True)


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        ("CREATE INDEX CONCURRENTLY i ON t (a)", True),
        ("create unique index\nconcurrently if not exists i on t (a)", True),
        ("DROP INDEX CONCURRENTLY i", True),
        ("REINDEX (VERBOSE) TABLE CONCURRENTLY t", True),
        ("CREATE INDEX i ON t (a)", False),
        ('CREATE INDEX "CONCURRENTLY" ON t (a)', False),
        ("REFRESH MATERIALIZED VIEW CONCURRENTLY v", False),  # an ordinary statement
    ],
)
def test_concurrent_statements_get_their_own_batch(statement: str, expected: bool) -> None:
    assert plan_batches([statement], True) == [Batch([statement], concurrent=expected)]
    if expected:
        with pytest.raises(BlastRadiusError, match="cannot run inside a transaction"):
            plan_batches([statement, "SELECT 1"], True)


def scenario() -> Scenario:
    return {
        "format": 1,
        "pools": {"app": 1},
        "classes": [
            {
                "name": "read",
                "pool": "app",
                "rate_per_sec": 0,
                "at_ms": [-100],
                "duration_ms": 2000,
                "distribution": "fixed",
                "locks": [{"relation": "t", "mode": "AccessShareLock"}],
            }
        ],
        "migration": [
            {
                "steps": [
                    {
                        "label": "ALTER",
                        "locks": [{"relation": "t", "mode": "AccessExclusiveLock"}],
                        "duration_ms": 1,
                    }
                ]
            }
        ],
        "warmup_ms": 100,
        "horizon_ms": 1000,
        "slo_ms": 100,
        "deadlock_timeout_ms": 1000,
        "retry": None,
    }


def test_engine_round_trip() -> None:
    result = simulate(scenario(), 0)
    assert result["migration"]["waits"][0]["blockers"] == ["read"]
    assert result["migration"]["duration_ms"] == 1901
    bounded = monte_carlo(with_lock_timeout(scenario(), 50), 0, 3)
    assert bounded["migration_failures"] == 3


def test_engine_errors_are_reported_as_user_errors() -> None:
    broken = scenario()
    broken["classes"][0]["pool"] = "nope"
    with pytest.raises(BlastRadiusError, match="unknown pool"):
        simulate(broken, 0)
