import re

import pytest
from blastradius import report
from blastradius.advice import alternatives, rewrites
from blastradius.scenario import Lock, Scenario, Step, monte_carlo


def lock(relation: str, mode: str) -> Lock:
    return {"relation": relation, "mode": f"{mode}Lock"}


def scenario(*steps: Step) -> Scenario:
    return {
        "format": 1,
        "pools": {"app": 5, "analytics": 1},
        "classes": [
            {
                "name": "report",
                "pool": "analytics",
                "rate_per_sec": 0,
                "at_ms": [-1000],
                "duration_ms": 8000,
                "distribution": "fixed",
                "locks": [lock("orders", "AccessShare")],
            },
            {
                "name": "checkout",
                "pool": "app",
                "rate_per_sec": 20,
                "at_ms": [],
                "duration_ms": 5,
                "distribution": "fixed",
                "locks": [lock("orders", "RowExclusive")],
            },
        ],
        "migration": [{"steps": list(steps)}],
        "warmup_ms": 1000,
        "horizon_ms": 15000,
        "slo_ms": 250,
        "deadlock_timeout_ms": 1000,
        "retry": None,
    }


def step(label: str, duration_ms: float, *locks: Lock) -> Step:
    return {"label": label, "locks": list(locks), "duration_ms": duration_ms}


EXCLUSIVE = lock("orders", "AccessExclusive")


@pytest.mark.parametrize(
    ("statement", "advice"),
    [
        ("CREATE INDEX i ON orders (a)", "CREATE INDEX CONCURRENTLY"),
        ("ALTER TABLE orders ADD CONSTRAINT f FOREIGN KEY (a) REFERENCES b", "NOT VALID"),
        ("ALTER TABLE orders ALTER a SET NOT NULL", "CHECK (column IS NOT NULL)"),
        ("ALTER TABLE orders ADD PRIMARY KEY (a)", "USING INDEX"),
        ("ALTER TABLE orders ALTER a TYPE bigint", "Add a new column"),
        ("ALTER TABLE orders ADD a uuid DEFAULT gen_random_uuid()", "set the default separately"),
        ("ALTER TABLE orders ADD a text DEFAULT 'UNIQUE'", "set the default separately"),
        ("DO $$ UNIQUE $$", "Move the slow part"),
    ],
)
def test_rewrites_fit_the_statement(statement: str, advice: str) -> None:
    s = scenario(step(statement, 3000, EXCLUSIVE))
    (found,) = rewrites(s, monte_carlo(s, 0, 1)["holds"])
    assert advice in found.advice
    assert found.problem == "runs for 3.0s while orders is locked against checkout, report"


def test_fast_or_harmless_statements_are_left_alone() -> None:
    s = scenario(
        step("CREATE INDEX i ON idle (a)", 9000, lock("idle", "Share")),
        step("CREATE INDEX j ON orders (a)", 5, lock("orders", "Share")),
    )
    assert rewrites(s, monte_carlo(s, 0, 1)["holds"]) == []


def test_slow_statement_after_a_lock_should_be_in_another_transaction() -> None:
    s = scenario(
        step("ALTER TABLE orders ADD a int", 5, EXCLUSIVE),
        step("UPDATE idle SET a = 1", 9000, lock("idle", "RowExclusive")),
    )
    (found,) = rewrites(s, monte_carlo(s, 0, 1)["holds"])
    assert found.statement.startswith("UPDATE")
    assert found.advice == "Commit before it, so that earlier locks are not held meanwhile."


def test_alternatives_are_simulated_and_reported() -> None:
    s = scenario(step("ALTER TABLE orders ADD a int", 5, EXCLUSIVE))
    result = monte_carlo(s, 0, 20)
    found = alternatives(s, result)
    assert [a.title for a in found] == [
        "--lock-timeout-ms 250 --retries 30 --retry-delay-ms 2000",
        "while report is not running",
    ]
    assert all(a.result["migration_failures"] == 0 for a in found)
    assert found[0].result["max_delay_ms"]["max"] < 300

    analysis = report.Analysis(s, result, [], found, max_stall_ms=1000)
    markdown = report.markdown(analysis)
    assert re.match(r"### Migration stall: 7\.\ds \(over the budget of 1\.0s\)", markdown)
    assert "| `checkout` |" in markdown
    assert "Safer ways to run it unchanged" in report.text(analysis)


def test_harmless_migration_needs_no_alternatives() -> None:
    s = scenario(step("ALTER TABLE idle ADD a int", 5, lock("idle", "AccessExclusive")))
    result = monte_carlo(s, 0, 5)
    assert alternatives(s, result) == []
    output = report.text(report.Analysis(s, result, [], [], None))
    assert "takes no lock that blocks this workload" in output
    assert "no request is held up" in report.markdown(report.Analysis(s, result, [], [], None))
