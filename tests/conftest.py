import os
import secrets
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

SCHEMA = Path(__file__).parent.parent / "examples/orders/schema.sql"


@pytest.fixture(scope="session")
def shadow() -> Iterator[str]:
    """A private copy of the example database, so test processes can run in parallel."""
    server = os.environ.get("BLASTRADIUS_TEST_DSN")
    if not server:
        pytest.skip("BLASTRADIUS_TEST_DSN is not set")
    name = f"blastradius_test_{secrets.token_hex(6)}"
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"'.encode())
        try:
            dsn = make_conninfo(server, dbname=name)
            with psycopg.connect(dsn) as connection:
                connection.execute(SCHEMA.read_bytes())
            yield dsn
        finally:
            admin.execute(f'DROP DATABASE "{name}" WITH (FORCE)'.encode())
