"""Disposable clones of the shadow database.

Migrations only ever execute inside a clone, so a shadow can be reused and a
mistyped DSN cannot migrate the database it points at.
"""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from blastradius.errors import BlastRadiusError

MINIMUM_VERSION = 14


def require_supported_version(connection: psycopg.Connection) -> None:
    version = connection.info.server_version // 10000
    if version < MINIMUM_VERSION:
        raise BlastRadiusError(
            f"PostgreSQL {version} is not supported; version {MINIMUM_VERSION} or later is needed"
        )


@contextmanager
def cloned_database(dsn: str) -> Iterator[str]:
    """Yield the DSN of a copy of the database, dropped on exit."""
    clone = f"blastradius_{secrets.token_hex(6)}"
    try:
        with psycopg.connect(dsn) as connection:
            source = connection.info.dbname
            require_supported_version(connection)
        # CREATE DATABASE needs its template idle, so connect elsewhere.
        maintenance = "template1" if source == "postgres" else "postgres"
        admin = psycopg.connect(make_conninfo(dsn, dbname=maintenance), autocommit=True)
    except psycopg.Error as error:
        raise BlastRadiusError(f"cannot connect to the shadow database: {error}") from error
    with admin:
        try:
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                    sql.Identifier(clone), sql.Identifier(source)
                )
            )
        except psycopg.Error as error:
            raise BlastRadiusError(
                f"cannot clone '{source}': {error}\n"
                "The role needs CREATEDB, and nothing else may be connected to the shadow."
            ) from error
        try:
            yield make_conninfo(dsn, dbname=clone)
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(clone))
            )
