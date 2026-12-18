"""Plain-text reports."""

from blastradius.scenario import MonteCarlo, Scenario, Simulation, Summary, Wait
from blastradius.verify import Measurement

MAX_WAITS = 3
_BARS = " ▁▂▃▄▅▆▇█"


def duration(ms: float) -> str:
    return f"{ms / 1000:.1f}s" if ms >= 1000 else f"{ms:.0f}ms"


def _timeline(summary: Summary, peak: int) -> str:
    top = len(_BARS) - 1
    # Round up, so any overdue request is visible.
    return "".join(_BARS[-(-count * top // max(peak, 1))] for count in summary["timeline"])


def _mode(mode: str) -> str:
    return mode.removesuffix("Lock")


def _wait(wait: Wait) -> str:
    waited = duration(wait["waited_ms"])
    blockers = ", ".join(wait["blockers"]) or "queued requests"
    if lock := wait["lock"]:
        wanted = f"{_mode(lock['mode'])} on {lock['relation']}, blocked by {blockers}"
        return f"waited {waited} for {wanted}"
    return f"waited {waited} for older transactions to end: {blockers}"


def _migration(simulation: Simulation) -> list[str]:
    migration = simulation["migration"]
    outcome = migration["outcome"].replace("_", " ")
    lines = [f"Migration: {outcome} after {duration(migration['duration_ms'])}"]
    if migration["retries"]:
        lines[0] += f", {migration['retries']} retries"
    for wait in migration["waits"][:MAX_WAITS]:
        lines += [f"  {wait['step']}", f"    {_wait(wait)}"]
    if (hidden := len(migration["waits"]) - MAX_WAITS) > 0:
        lines.append(f"  and {hidden} more waits")
    return lines


def _impact(scenario: Scenario, summary: Summary) -> list[str]:
    rows = [("query", "requests", "impacted", "failed", "max delay")]
    for impact in summary["classes"]:
        rows.append(
            (
                scenario["classes"][impact["class"]]["name"],
                str(impact["total"]),
                str(impact["impacted"]),
                str(impact["failed"]),
                duration(impact["max_delay_ms"]),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    return [
        "  "
        + row[0].ljust(widths[0])
        + "".join("  " + cell.rjust(width) for cell, width in zip(row[1:], widths[1:], strict=True))
        for row in rows
    ]


def locks(scenario: Scenario) -> str:
    lines = ["Locks taken by the migration"]
    for transaction in scenario["migration"]:
        for step in transaction["steps"]:
            for lock in step["locks"]:
                lines.append(f"  {_mode(lock['mode']):<20} {lock['relation']:<28} {step['label']}")
    if len(lines) == 1:
        lines.append("  none on existing relations")
    return "\n".join(lines)


def prediction(scenario: Scenario, result: MonteCarlo) -> str:
    worst, stall = result["worst"], result["stall_ms"]
    summary = worst["summary"]
    lines = [
        f"Predicted stall over {result['runs']} simulated runs",
        f"  median {duration(stall['p50'])}   p95 {duration(stall['p95'])}"
        f"   worst {duration(stall['max'])}",
    ]
    lines.append(f"  migration takes {duration(result['migration_ms']['p50'])} (median)")
    if result["migration_failures"]:
        lines.append(f"  migration aborted in {result['migration_failures']} of them")
    if summary["impacted"]:
        start, end = summary["timeline_span_ms"]
        peak = max(summary["timeline"])
        lines += [
            "",
            f"Worst case (seed {worst['seed']})",
            *_migration(worst),
            f"Requests: {summary['impacted']} of {summary['total']} delayed by more than "
            f"{duration(scenario['slo_ms'])} or failed",
            *_impact(scenario, summary),
            f"Overdue requests over time (peak {peak})",
            f"  |{_timeline(summary, peak)}|",
            f"  {duration(start) if start >= 0 else '-' + duration(-start)} to {duration(end)}, "
            "migration starts at 0",
        ]
        for pool, exhausted in worst["pool_exhausted_ms"].items():
            if exhausted:
                lines.append(f"Pool '{pool}' had no free connection for {duration(exhausted)}")
    if worst["truncated"]:
        lines.append(
            "warning: still stalled when traffic ended; raise horizon_ms for a true figure"
        )
    if result["baseline_impacted"]:
        lines.append(
            f"warning: {result['baseline_impacted']} requests are impacted without any migration; "
            "the workload overloads its pools by itself"
        )
    return "\n".join(lines)


def comparison(predicted: Simulation, measured: Measurement) -> str:
    p, m = predicted["summary"], measured.summary
    rows = [
        ("", "predicted", "measured"),
        ("stall", duration(p["stall_ms"]), duration(m["stall_ms"])),
        ("longest delay", duration(p["max_delay_ms"]), duration(m["max_delay_ms"])),
        ("impacted requests", str(p["impacted"]), str(m["impacted"])),
        ("failed requests", str(p["failed"]), str(m["failed"])),
        ("migration", predicted["migration"]["outcome"], measured.migration_outcome),
        (
            "migration time",
            duration(predicted["migration"]["duration_ms"]),
            duration(measured.migration_ms),
        ),
    ]
    peak = max([*p["timeline"], *m["timeline"], 1])
    return "\n".join(
        [
            f"Prediction against real PostgreSQL (seed {predicted['seed']})",
            *(f"  {name:<18} {a:>12} {b:>12}" for name, a, b in rows),
            f"  predicted |{_timeline(p, peak)}|",
            f"  measured  |{_timeline(m, peak)}|",
        ]
    )
