"""Decide how the statements of a migration are committed."""

import re
from dataclasses import dataclass

from blastradius.errors import BlastRadiusError
from blastradius.sqlsplit import without_literals

_BEGIN = re.compile(r"(BEGIN|START\s+TRANSACTION)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_COMMIT = re.compile(r"(COMMIT|END)(\s+(WORK|TRANSACTION))?", re.IGNORECASE)
_TRANSACTION_CONTROL = re.compile(
    r"(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT|PREPARE\s+TRANSACTION)\b", re.IGNORECASE
)
_CONCURRENT = re.compile(
    r"(CREATE\s+(UNIQUE\s+)?INDEX|DROP\s+INDEX|REINDEX\s*(\([^)]*\))?\s*(INDEX|TABLE))"
    r"\s+CONCURRENTLY\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Batch:
    """Statements that commit together."""

    statements: list[str]
    concurrent: bool = False
    """A single CONCURRENTLY statement, which manages its own transactions."""


def plan_batches(statements: list[str], single_transaction: bool) -> list[Batch]:
    """A BEGIN ... COMMIT around all statements always means one transaction."""
    if not statements:
        raise BlastRadiusError("the migration contains no statements")
    if _BEGIN.fullmatch(statements[0]) and _COMMIT.fullmatch(statements[-1]):
        statements, single_transaction = statements[1:-1], True
    elif len(statements) == 1:
        single_transaction = False
    for statement in statements:
        if _TRANSACTION_CONTROL.match(statement):
            raise BlastRadiusError(
                f"'{label(statement)}': transaction control is only supported "
                "as a BEGIN ... COMMIT around the whole migration"
            )
    if not single_transaction:
        return [Batch([s], concurrent=is_concurrent(s)) for s in statements]
    for statement in statements:
        if is_concurrent(statement):
            raise BlastRadiusError(
                f"'{label(statement)}' cannot run inside a transaction. "
                "Put it in its own file, or use --autocommit."
            )
    return [Batch(statements)] if statements else []


def is_concurrent(statement: str) -> bool:
    return _CONCURRENT.match(without_literals(statement)) is not None


def one_line(statement: str) -> str:
    return " ".join(statement.split())


def label(statement: str, width: int = 72) -> str:
    text = one_line(statement)
    return text if len(text) <= width else text[: width - 1] + "…"
