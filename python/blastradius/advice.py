"""Suggest safer ways to run the same migration.

Nothing is suggested from the SQL alone. A statement is only mentioned if it was
slow on the shadow while blocking part of the workload, and every alternative
way of running it comes with its own prediction.
"""

import re
from dataclasses import dataclass

from blastradius.scenario import (
    Hold,
    MonteCarlo,
    Scenario,
    monte_carlo,
    with_lock_timeout,
    without_queries,
)
from blastradius.sqlsplit import without_literals

RETRIES = 30
RETRY_DELAY_MS = 2000


@dataclass(frozen=True)
class Alternative:
    """Another way to run the migration, with what it would lead to."""

    title: str
    result: MonteCarlo


@dataclass(frozen=True)
class Rewrite:
    """A statement to change."""

    statement: str
    problem: str
    advice: str


_REWRITES = [
    (
        r"CREATE\s+(UNIQUE\s+)?INDEX\b",
        "Use CREATE INDEX CONCURRENTLY, outside a transaction.",
    ),
    (
        r"REFRESH\s+MATERIALIZED\s+VIEW\b",
        "Use REFRESH MATERIALIZED VIEW CONCURRENTLY. It needs a unique index on the view.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bUSING\s+INDEX\b",
        "Set the indexed columns NOT NULL beforehand, so this does not scan the table.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bADD\b.*\b(PRIMARY\s+KEY|UNIQUE)\b",
        "Build the index first with CREATE UNIQUE INDEX CONCURRENTLY, then add the constraint "
        "with USING INDEX.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bADD\b.*\b(REFERENCES|CHECK)\b",
        "Add the constraint as NOT VALID, commit, then run ALTER TABLE ... VALIDATE CONSTRAINT.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bSET\s+NOT\s+NULL\b",
        "Add CHECK (column IS NOT NULL) NOT VALID, commit, VALIDATE it, commit, then SET NOT NULL. "
        "PostgreSQL then trusts the constraint instead of scanning the table.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bTYPE\b",
        "This rewrites the table. Add a new column, fill it in batches, then switch to it.",
    ),
    (
        r"ALTER\s+TABLE\b.*\bADD\b",
        "This rewrites the table, probably for a default that differs per row. Add the column "
        "without it, set the default separately, then fill existing rows in batches.",
    ),
    (
        r"(UPDATE|DELETE|INSERT|WITH|MERGE)\b",
        "Split it into small batches that commit separately.",
    ),
]


def rewrites(scenario: Scenario, holds: list[Hold]) -> list[Rewrite]:
    found = []
    for t, transaction in enumerate(scenario["migration"]):
        for s, step in enumerate(transaction["steps"]):
            if step["duration_ms"] <= scenario["slo_ms"]:
                continue
            here = [h for h in holds if h["transaction"] == t]
            own = [h for h in here if h["step"] == s]
            earlier = [h for h in here if h["step"] < s]
            advice = []
            if earlier:
                advice.append("Commit before it, so that earlier locks are not held meanwhile.")
            if own:
                advice += _rewrite(step["label"])
            if own or earlier:
                relations = sorted({h["relation"] for h in own or earlier})
                blocked = sorted({name for h in own + earlier for name in h["blocks"]})
                found.append(
                    Rewrite(
                        step["label"],
                        f"runs for {step['duration_ms'] / 1000:.1f}s while {', '.join(relations)} "
                        f"is locked against {', '.join(blocked)}",
                        " ".join(advice) or "Move the slow part out of this transaction.",
                    )
                )
    return found


def _rewrite(statement: str) -> list[str]:
    code = without_literals(statement)
    for pattern, advice in _REWRITES:
        if re.match(pattern, code, re.IGNORECASE | re.DOTALL):
            return [advice]
    return []


def alternatives(scenario: Scenario, result: MonteCarlo) -> list[Alternative]:
    """Ways of running the unchanged migration that at least halve the longest delay."""
    waits = [w for w in result["worst"]["migration"]["waits"] if w["lock"]]
    if not waits or result["stall_ms"]["p95"] <= scenario["slo_ms"]:
        return []
    options: list[tuple[str, Scenario]] = []
    timeout = max(50, scenario["slo_ms"])
    if scenario["retry"] is None:
        options.append(
            (
                f"--lock-timeout-ms {timeout:.0f} --retries {RETRIES} "
                f"--retry-delay-ms {RETRY_DELAY_MS}",
                {
                    **with_lock_timeout(scenario, timeout),
                    "retry": {"attempts": RETRIES, "delay_ms": RETRY_DELAY_MS},
                },
            )
        )
    slow = {c["name"] for c in scenario["classes"] if c["duration_ms"] > scenario["slo_ms"]}
    if culprits := slow & {name for wait in waits for name in wait["blockers"]}:
        options.append(
            (
                f"while {', '.join(sorted(culprits))} is not running",
                without_queries(scenario, culprits),
            )
        )
    seed, runs = result["first_seed"], result["runs"]
    found = [Alternative(title, monte_carlo(option, seed, runs)) for title, option in options]
    limit = result["max_delay_ms"]["p95"] / 2
    return [a for a in found if a.result["max_delay_ms"]["p95"] <= limit]
