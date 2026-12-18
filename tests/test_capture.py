"""Lock capture against a real PostgreSQL server."""

import io
import json
import secrets
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest
from blastradius import cli
from blastradius.capture import capture
from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch
from blastradius.scenario import Scenario, Step
from blastradius.workload import Workload

ROOT = Path(__file__).parent.parent


def workload(**query: object) -> Workload:
    defaults = {"name": "q", "sql": "SELECT * FROM orders", "rate_per_sec": 1}
    return Workload.model_validate({"pools": {"app": 1}, "queries": [defaults | query]})


def captured(dsn: str, *statements: str) -> Scenario:
    return capture(dsn, workload(), [Batch(list(statements))]).scenario


def locks(step: Step) -> dict[str, str]:
    return {lock["relation"]: lock["mode"] for lock in step["locks"]}


def test_migration_locks_per_statement(shadow: str) -> None:
    steps = captured(
        shadow,
        "ALTER TABLE products ADD COLUMN sku text",
        "CREATE INDEX ON orders (total_cents)",
    )["migration"][0]["steps"]
    assert [s["label"].split()[0] for s in steps] == ["ALTER", "CREATE", "COMMIT"]
    assert locks(steps[0]) == {"public.products": "AccessExclusiveLock"}
    assert locks(steps[1])["public.orders"] == "ShareLock"


def test_dropping_a_foreign_key_locks_the_referenced_table(shadow: str) -> None:
    sql = "ALTER TABLE orders DROP CONSTRAINT orders_customer_id_fkey"
    steps = captured(shadow, sql)["migration"][0]["steps"]
    assert locks(steps[0])["public.orders"] == "AccessExclusiveLock"
    assert locks(steps[0])["public.customers"] == "AccessExclusiveLock"


def test_insert_locks_the_referenced_table(shadow: str) -> None:
    sql = "INSERT INTO orders (customer_id, total_cents) VALUES (1, 1)"
    scenario = capture(shadow, workload(sql=sql), [Batch(["SELECT 1"])]).scenario
    held = {(lock["relation"], lock["mode"]) for lock in scenario["classes"][0]["locks"]}
    assert ("public.orders", "RowExclusiveLock") in held
    assert ("public.customers", "RowShareLock") in held


def test_renamed_and_dropped_tables_keep_the_name_the_workload_uses(shadow: str) -> None:
    steps = captured(shadow, "ALTER TABLE products RENAME TO items", "DROP TABLE orders")[
        "migration"
    ][0]["steps"]
    assert locks(steps[0]) == {"public.products": "AccessExclusiveLock"}
    assert locks(steps[1])["public.orders"] == "AccessExclusiveLock"


def test_lock_timeout_set_by_the_migration_is_honoured(shadow: str) -> None:
    sql = ["SET LOCAL lock_timeout = '2s'", "ALTER TABLE orders ADD COLUMN a int"]
    steps = captured(shadow, *sql)["migration"][0]["steps"]
    assert [s.get("lock_timeout_ms") for s in steps] == [None, 2000, None]
    override = capture(shadow, workload(), [Batch(sql[1:])], lock_timeout_ms=300).scenario
    assert override["migration"][0]["steps"][0]["lock_timeout_ms"] == 300


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("VACUUM orders", "cannot run inside a transaction block"),
        ("ALTER TABLE nope ADD COLUMN a int", 'relation "nope" does not exist'),
    ],
)
def test_migration_errors(shadow: str, sql: str, message: str) -> None:
    with pytest.raises(BlastRadiusError, match=message):
        captured(shadow, sql)


def test_shadow_is_untouched_and_clones_are_dropped(
    shadow: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[str] = []
    random_name = secrets.token_hex

    def recording(size: int) -> str:
        created.append(random_name(size))
        return created[-1]

    monkeypatch.setattr(secrets, "token_hex", recording)
    captured(shadow, "DROP TABLE orders")
    with pytest.raises(BlastRadiusError):
        captured(shadow, "SELECT 1/0")
    with psycopg.connect(shadow) as connection:
        databases = connection.execute("SELECT datname FROM pg_database").fetchall()
        assert connection.execute("SELECT count(*) FROM orders").fetchone() == (20000,)
    assert len(created) == 2
    assert not any(suffix in name for (name,) in databases for suffix in created)


def run_cli(monkeypatch: pytest.MonkeyPatch, *args: object) -> int:
    monkeypatch.setattr(sys, "argv", ["blastradius", *map(str, args)])
    return cli.main()


def test_cli_budget_and_saved_scenario(
    shadow: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    example, saved = ROOT / "examples/orders", tmp_path / "scenario.json"
    args = [example / "migration.sql", "-w", example / "workload.yaml", "--dsn", shadow]
    budget = ["--runs", 20, "--max-stall-ms", 1000]
    assert run_cli(monkeypatch, "check", *args, "--save", saved, *budget) == cli.OVER_BUDGET
    output = capsys.readouterr().out
    assert "blocked by sales_report" in output
    assert "--lock-timeout-ms 250 --retries 30" in output

    # The same scenario fits the budget once lock_timeout bounds the wait.
    assert run_cli(monkeypatch, "simulate", saved, "--lock-timeout-ms", 500, *budget) == 0
    capsys.readouterr()
    assert run_cli(monkeypatch, "simulate", saved, "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["result"]["baseline_impacted"] == 0

    assert run_cli(monkeypatch, "simulate", tmp_path / "missing.json") == cli.FAILED
    assert "cannot read" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT * FROM orders WHERE id = $1", {("public.orders", "AccessShareLock")}),
        (
            "INSERT INTO orders (customer_id, total_cents) VALUES ($1, $2)",
            {("public.orders", "RowExclusiveLock"), ("public.customers", "RowShareLock")},
        ),
        (
            "DELETE FROM customers WHERE id = $1",
            {("public.customers", "RowExclusiveLock"), ("public.orders", "RowShareLock")},
        ),
    ],
)
def test_parameterised_queries_lock_what_execution_would(
    shadow: str, sql: str, expected: set[tuple[str, str]]
) -> None:
    load = workload(sql=sql, duration_ms=1)
    held = capture(shadow, load, [Batch(["SELECT 1"])]).scenario["classes"][0]["locks"]
    tables = {"public.orders", "public.customers", "public.products"}
    actual = {(lock["relation"], lock["mode"]) for lock in held if lock["relation"] in tables}
    assert actual == expected


def test_unplannable_sampled_query_is_skipped_and_reported(shadow: str) -> None:
    load = Workload.model_validate(
        {
            "pools": {"app": 1},
            "queries": [
                {"name": "bad", "sql": "SELECT $1 FROM gone", "rate_per_sec": 1, "duration_ms": 1},
                {"name": "good", "sql": "SELECT 1", "rate_per_sec": 1},
            ],
        }
    )
    result = capture(shadow, load, [Batch(["SELECT 1"])])
    assert [c["name"] for c in result.scenario["classes"]] == ["good"]
    assert list(result.skipped) == ["bad"]


def test_declared_locks_must_exist(shadow: str) -> None:
    load = workload(sql=None, locks={"public.nope": ["ShareLock"]}, duration_ms=1)
    with pytest.raises(BlastRadiusError, match=r"public\.nope"):
        capture(shadow, load, [Batch(["SELECT 1"])])


@pytest.mark.parametrize(
    ("sql", "waits"),
    [
        (
            "CREATE INDEX CONCURRENTLY new ON orders (total_cents)",
            [{"lockers": "ShareLock"}, "transactions"],
        ),
        ("REINDEX TABLE CONCURRENTLY orders", [{"lockers": "ShareLock"}, "transactions"]),
        ("DROP INDEX CONCURRENTLY spare", [{"lockers": "AccessExclusiveLock"}]),
    ],
)
def test_concurrent_commands(shadow: str, sql: str, waits: list[object]) -> None:
    setup = Batch(["CREATE INDEX spare ON orders (total_cents)"])
    migration = [setup, Batch([sql], concurrent=True)]
    steps = capture(shadow, workload(), migration, 5000).scenario["migration"][1]["steps"]
    assert [s.get("wait_for") for s in steps] == waits
    assert locks(steps[0])["public.orders"] == "ShareUpdateExclusiveLock"
    assert all(s.get("lock_timeout_ms") == 5000 for s in steps)
    assert 0 < steps[0]["duration_ms"] < 2000


def test_failing_concurrent_command_is_reported(shadow: str) -> None:
    sql = "CREATE UNIQUE INDEX CONCURRENTLY ON orders (customer_id)"
    with pytest.raises(BlastRadiusError, match="could not create unique index"):
        capture(shadow, workload(), [Batch([sql], concurrent=True)])


def test_several_files_and_standard_input(
    shadow: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    first = tmp_path / "1.sql"
    first.write_text("ALTER TABLE products ADD COLUMN sku text; ALTER TABLE products ADD a int")
    monkeypatch.setattr(sys, "stdin", io.StringIO("CREATE INDEX CONCURRENTLY ON products (sku)"))
    args = [first, "-", "-w", ROOT / "examples/orders/workload.yaml", "--dsn", shadow]
    assert run_cli(monkeypatch, "check", *args, "--runs", 5, "--format", "json") == 0
    migration = json.loads(capsys.readouterr().out)["scenario"]["migration"]
    assert [len(t["steps"]) for t in migration] == [3, 2]


def test_interrupted_run_drops_its_clone(shadow: str, tmp_path: Path) -> None:
    load = tmp_path / "workload.yaml"
    load.write_text("{pools: {app: 1}, queries: [{name: q, sql: SELECT 1, rate_per_sec: 1}]}")
    marker = secrets.token_hex(8)
    migration = tmp_path / "migration.sql"
    migration.write_text(f"SELECT pg_sleep(60), '{marker}'")

    command = [sys.executable, "-m", "blastradius", "check", migration, "-w", load, "--dsn", shadow]
    process = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    try:
        # Not connected to the shadow itself: a database in use cannot be cloned.
        server = psycopg.conninfo.make_conninfo(shadow, dbname="postgres")
        with psycopg.connect(server, autocommit=True) as connection:
            running = None
            deadline = time.monotonic() + 15
            while running is None:
                assert time.monotonic() < deadline, "the migration never started"
                running = connection.execute(
                    "SELECT datname FROM pg_stat_activity "
                    "WHERE query LIKE %s AND pid <> pg_backend_pid()",
                    [f"%{marker}%"],
                ).fetchone()
                time.sleep(0.05)
            process.terminate()
            assert process.wait(timeout=15) == cli.INTERRUPTED
            database = connection.execute("SELECT FROM pg_database WHERE datname = %s", running)
            assert database.fetchone() is None
    finally:
        process.kill()
