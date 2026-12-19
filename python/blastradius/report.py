"""Reports for people: plain text and Markdown."""

from dataclasses import dataclass

from blastradius import __version__
from blastradius.advice import Alternative, Rewrite
from blastradius.migration import label
from blastradius.scenario import MonteCarlo, Percentiles, Scenario, Simulation, Summary, Wait
from blastradius.verify import Measurement

MAX_WAITS = 3
MAX_HOLDS = 8
MAX_NAMES = 5
_BARS = " ▁▂▃▄▅▆▇█"


@dataclass(frozen=True)
class Analysis:
    scenario: Scenario
    result: MonteCarlo
    rewrites: list[Rewrite]
    alternatives: list[Alternative]
    max_stall_ms: float | None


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
        lines += [f"  {label(wait['step'])}", f"    {_wait(wait)}"]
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


def _locks(analysis: Analysis) -> list[str]:
    lines = []
    for hold in analysis.result["holds"][:MAX_HOLDS]:
        step = analysis.scenario["migration"][hold["transaction"]]["steps"][hold["step"]]
        lines += [
            f"  {label(step['label'])}",
            f"    {_mode(hold['mode'])} on {hold['relation']} for {duration(hold['held_ms'])}, "
            f"blocks {_names(hold['blocks'])}",
        ]
    if not lines:
        return ["The migration takes no lock that blocks this workload"]
    if (hidden := len(analysis.result["holds"]) - MAX_HOLDS) > 0:
        lines.append(f"  and {hidden} more")
    return ["Locks that block your queries", *lines]


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:MAX_NAMES])
    hidden = len(names) - MAX_NAMES
    return f"{shown} and {hidden} more" if hidden > 0 else shown


def _outcome(result: MonteCarlo) -> str:
    if aborted := result["migration_failures"]:
        migration = f"aborts in {aborted} of {result['runs']} runs"
    else:
        migration = f"completes in {duration(result['migration_ms']['p95'])}"
    return (
        f"stall {duration(result['stall_ms']['p95'])}, longest delay "
        f"{duration(result['max_delay_ms']['p95'])}, migration {migration}"
    )


def _warnings(analysis: Analysis) -> list[str]:
    worst, result = analysis.result["worst"], analysis.result
    lines = []
    if worst["truncated"]:
        lines.append("still stalled when traffic ended; raise horizon_ms for a true figure")
    if result["baseline_impacted"]:
        lines.append(
            f"{result['baseline_impacted']} requests are impacted without any migration; "
            "the workload overloads its pools by itself"
        )
    if any(
        worst["migration"]["outcome"] == "lock_timeout" and wait["lock"] is None
        for wait in worst["migration"]["waits"][-1:]
    ):
        lines.append(
            "a CONCURRENTLY command that times out leaves an invalid index behind; "
            "drop it before trying again"
        )
    return lines


def text(analysis: Analysis) -> str:
    scenario, result = analysis.scenario, analysis.result
    worst = result["worst"]
    summary = worst["summary"]
    lines = [
        *_locks(analysis),
        "",
        f"Prediction from {result['runs']} simulated runs",
        _percentiles("stall", result["stall_ms"]),
        _percentiles("longest delay", result["max_delay_ms"]),
        _percentiles("migration time", result["migration_ms"]),
    ]
    if result["migration_failures"]:
        lines.append(f"  migration aborted in {result['migration_failures']} runs")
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
    if analysis.rewrites:
        lines += ["", "Statements to change"]
        for rewrite in analysis.rewrites:
            lines += [
                f"  {label(rewrite.statement)}",
                f"    {rewrite.problem}",
                f"    {rewrite.advice}",
            ]
    if analysis.alternatives:
        lines += ["", "Safer ways to run it unchanged (p95)"]
        for alternative in analysis.alternatives:
            lines += [f"  {alternative.title}", f"    {_outcome(alternative.result)}"]
    if warnings := _warnings(analysis):
        lines += ["", *(f"warning: {warning}" for warning in warnings)]
    return "\n".join(lines)


def _percentiles(name: str, values: Percentiles) -> str:
    return (
        f"  {name:<15} median {duration(values['p50']):<8} p95 {duration(values['p95']):<8} "
        f"worst {duration(values['max'])}"
    )


def markdown(analysis: Analysis) -> str:
    scenario, result = analysis.scenario, analysis.result
    worst = result["worst"]
    stall = result["stall_ms"]["p95"]
    if analysis.max_stall_ms is not None and stall > analysis.max_stall_ms:
        verdict = f"over the budget of {duration(analysis.max_stall_ms)}"
    elif stall:
        verdict = "for part of your traffic"
    else:
        verdict = "no request is held up noticeably"
    lines = [f"### Migration stall: {duration(stall)} ({verdict})", ""]
    if worst["summary"]["impacted"]:
        for wait in worst["migration"]["waits"][:MAX_WAITS]:
            lines += [f"- {_code(label(wait['step']))} {_wait(wait)}"]
        lines += [
            "",
            "| Query | Requests | Impacted | Failed | Longest delay |",
            "|---|--:|--:|--:|--:|",
        ]
        for impact in worst["summary"]["classes"]:
            if impact["impacted"]:
                name = scenario["classes"][impact["class"]]["name"]
                lines.append(
                    f"| {_code(name)} | {impact['total']} | {impact['impacted']} "
                    f"| {impact['failed']} | {duration(impact['max_delay_ms'])} |"
                )
        lines.append("")
    if analysis.rewrites:
        lines += ["**Statements to change**", ""]
        for rewrite in analysis.rewrites:
            lines.append(f"- {_code(label(rewrite.statement))} {rewrite.problem}. {rewrite.advice}")
        lines.append("")
    if analysis.alternatives:
        lines += ["**Safer ways to run it unchanged**", ""]
        for alternative in analysis.alternatives:
            lines.append(f"- {_code(alternative.title)}: {_outcome(alternative.result)}")
        lines.append("")
    lines += [f"> Warning: {warning}\n" for warning in _warnings(analysis)]
    lines.append(
        f"<sub>blastradius {__version__}: stall is the 95th percentile of {result['runs']} "
        f"simulated runs, the table is the worst one (seed {worst['seed']}).</sub>"
    )
    return "\n".join(lines)


def _code(text: str) -> str:
    """Inline code that survives backticks and, inside tables, pipes."""
    return (
        "`` " + text.replace("|", "\\|") + " ``" if "`" in text else f"`{text}`".replace("|", "\\|")
    )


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
            f"The replay keeps a connection for {measured.connection_overhead_ms:.1f}ms beyond "
            "each query. This was measured before the migration and is part of the prediction.",
        ]
    )
