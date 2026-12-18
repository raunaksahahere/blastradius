"""Sampling a live database, and using the result."""

import threading
import time
from pathlib import Path

import psycopg
import pytest
from blastradius.capture import capture
from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch
from blastradius.sample import sample
from blastradius.scenario import monte_carlo
from blastradius.workload import load_workload


@pytest.fixture
def live(shadow: str) -> str:
    with psycopg.connect(shadow, autocommit=True) as connection:
        connection.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
    return shadow


def test_sampled_workload_reproduces_the_traffic(live: str, tmp_path: Path) -> None:
    stop = threading.Event()

    def traffic() -> None:
        with psycopg.connect(live, autocommit=True) as connection:
            while not stop.wait(0.05):
                connection.execute("SELECT * FROM products WHERE id = %s", [7])
                connection.execute(
                    "SELECT extract(epoch FROM now() - interval '1 day') /* secret */"
                )

    def forgotten_transaction() -> None:
        with psycopg.connect(live) as connection:
            connection.execute("SELECT count(*) FROM orders WHERE total_cents <> 123456")
            stop.wait()

    threads = [threading.Thread(target=t) for t in (traffic, forgotten_transaction)]
    for thread in threads:
        thread.start()
    messages: list[str] = []
    try:
        time.sleep(0.5)
        text = sample(live, 4, 100, messages.append)
    finally:
        stop.set()
        for thread in threads:
            thread.join()

    assert "123456" not in text
    assert "secret" not in text
    assert "pg_stat_activity" not in text  # our own queries
    path = tmp_path / "workload.yaml"
    path.write_text(text)
    workload = load_workload(path)
    products = next(q for q in workload.queries if q.name.startswith("select_products"))
    assert products.sql == "SELECT * FROM products WHERE id = $1"
    assert products.rate_per_sec == pytest.approx(19, abs=4)
    idle = next(q for q in workload.queries if q.name == "long_transaction_1")
    assert idle.locks is not None
    assert idle.locks["public.orders"] == ["AccessShareLock"]
    assert idle.duration_ms is not None
    # One was always in progress.
    assert idle.rate_per_sec * idle.duration_ms / 1000 == pytest.approx(1, abs=0.05)

    # The sample is enough to predict that the migration gets stuck behind it.
    captured = capture(live, workload, [Batch(["ALTER TABLE orders ADD COLUMN note text"])])
    assert captured.skipped == {}
    result = monte_carlo(captured.scenario, 0, 50)
    assert result["baseline_impacted"] == 0
    worst = result["worst"]
    assert worst["migration"]["waits"][0]["blockers"] == ["long_transaction_1"]


def test_missing_extension_is_explained(shadow: str) -> None:
    server = psycopg.conninfo.make_conninfo(shadow, dbname="template1")
    with pytest.raises(BlastRadiusError, match="pg_stat_statements is not installed"):
        sample(server, 1, 10, lambda _: None)
