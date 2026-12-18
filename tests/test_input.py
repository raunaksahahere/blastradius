"""Validation of everything a user can get wrong without a database."""

from pathlib import Path

import pytest
from blastradius.capture import group_transactions
from blastradius.errors import BlastRadiusError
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


def test_transaction_grouping() -> None:
    assert group_transactions(["A", "B"], True) == [["A", "B"]]
    assert group_transactions(["A", "B"], False) == [["A"], ["B"]]
    assert group_transactions(["begin", "A", "B", "Commit"], False) == [["A", "B"]]
    with pytest.raises(BlastRadiusError, match="transaction control"):
        group_transactions(["A", "COMMIT", "B"], True)
    with pytest.raises(BlastRadiusError, match="no statements"):
        group_transactions([], True)


def scenario() -> Scenario:
    return {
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
