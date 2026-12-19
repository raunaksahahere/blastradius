"""Command line interface."""

import argparse
import io
import json
import os
import signal
import sys
from pathlib import Path
from typing import cast

from blastradius import __version__, report
from blastradius.advice import alternatives, rewrites
from blastradius.capture import capture
from blastradius.errors import BlastRadiusError
from blastradius.migration import Batch, plan_batches
from blastradius.sample import sample
from blastradius.scenario import Retry, Scenario, monte_carlo, simulate, with_lock_timeout
from blastradius.sqlsplit import split_statements
from blastradius.verify import measure
from blastradius.workload import load_workload

OVER_BUDGET = 1
FAILED = 2
INTERRUPTED = 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blastradius",
        description="Predict the outage a PostgreSQL migration will cause before you run it.",
        epilog="Exit status: 0 ok, 1 predicted stall over --max-stall-ms, 2 error.",
    )
    parser.add_argument("--version", action="version", version=f"blastradius {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    database = argparse.ArgumentParser(add_help=False)
    database.add_argument(
        "migration",
        nargs="+",
        help="SQL files in the order they run, each its own transaction; - for standard input",
    )
    database.add_argument("-w", "--workload", type=Path, required=True, help="workload YAML file")
    database.add_argument(
        "--dsn",
        default=os.environ.get("BLASTRADIUS_DSN"),
        help="shadow database; it is cloned, never modified (default: $BLASTRADIUS_DSN)",
    )
    database.add_argument(
        "--autocommit",
        action="store_true",
        help="commit after every statement instead of once at the end",
    )

    timeout = argparse.ArgumentParser(add_help=False)
    timeout.add_argument(
        "--lock-timeout-ms", type=_positive, help="run the migration with this lock_timeout"
    )
    timeout.add_argument(
        "--retries",
        type=_natural,
        help="retry a transaction this many times when it hits lock_timeout (default: 0)",
    )
    timeout.add_argument(
        "--retry-delay-ms", type=_positive, default=1000, help="pause before a retry (default 1000)"
    )
    seeded = argparse.ArgumentParser(add_help=False)
    seeded.add_argument("--seed", type=_natural, default=0, help="first random seed (default: 0)")

    runs = argparse.ArgumentParser(add_help=False)
    runs.add_argument(
        "--runs", type=_positive_int, default=200, help="runs to simulate (default: 200)"
    )
    runs.add_argument(
        "--max-stall-ms", type=_positive, help="exit with status 1 if the p95 stall exceeds this"
    )
    runs.add_argument(
        "--format",
        choices=["text", "markdown", "json"],
        default="text",
        help="markdown suits pull request comments (default: text)",
    )

    check = commands.add_parser(
        "check", parents=[database, timeout, seeded, runs], help="capture and simulate"
    )
    check.add_argument("--save", type=Path, help="also write the captured scenario here")
    simulation = commands.add_parser(
        "simulate", parents=[timeout, seeded, runs], help="simulate a saved scenario, no database"
    )
    simulation.add_argument("scenario", type=Path, help="file written by check --save")
    commands.add_parser(
        "verify",
        parents=[database, timeout, seeded],
        help="run workload and migration on a real clone and compare with the prediction",
    )
    sampling = commands.add_parser(
        "sample",
        help="write a workload file by watching a live database, read-only",
        description="Write a workload file by watching a live database. Only reads statistics "
        "views. Needs pg_stat_statements and the pg_read_all_stats role.",
    )
    sampling.add_argument("--dsn", required=True, help="the live database to watch")
    sampling.add_argument("-o", "--output", type=Path, required=True, help="file to write")
    sampling.add_argument(
        "--seconds", type=_positive, default=60, help="how long to watch (default: 60)"
    )
    sampling.add_argument(
        "--limit",
        type=_positive_int,
        default=100,
        help="keep this many statements by calls and by total time (default: 100)",
    )
    return parser


def _positive(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise argparse.ArgumentTypeError("must be a positive number")
    return value


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _natural(text: str) -> int:
    value = int(text)
    if not 0 <= value < 2**64:
        raise argparse.ArgumentTypeError("must be between 0 and 2^64 - 1")
    return value


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise BlastRadiusError(f"cannot read {path}: {error.strerror}") from error


def _batches(path: str, autocommit: bool) -> list[Batch]:
    text = sys.stdin.read() if path == "-" else _read(Path(path))
    try:
        return plan_batches(split_statements(text), not autocommit)
    except BlastRadiusError as error:
        raise BlastRadiusError(f"{path}: {error}") from error


def _predict(args: argparse.Namespace, scenario: Scenario) -> int:
    result = monte_carlo(scenario, args.seed, args.runs)
    if args.format == "json":
        print(json.dumps({"version": __version__, "scenario": scenario, "result": result}))
    else:
        analysis = report.Analysis(
            scenario,
            result,
            rewrites(scenario, result["holds"]),
            alternatives(scenario, result),
            args.max_stall_ms,
        )
        render = report.markdown if args.format == "markdown" else report.text
        print(render(analysis))
    if args.max_stall_ms is not None and result["stall_ms"]["p95"] > args.max_stall_ms:
        print(
            f"\np95 stall {report.duration(result['stall_ms']['p95'])} exceeds the budget of "
            f"{report.duration(args.max_stall_ms)}",
            file=sys.stderr,
        )
        return OVER_BUDGET
    return 0


def _retry(args: argparse.Namespace) -> Retry | None:
    if not args.retries:
        return None
    return {"attempts": args.retries, "delay_ms": args.retry_delay_ms}


def _tell(message: str) -> None:
    print(message, file=sys.stderr)


def _write(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as error:
        raise BlastRadiusError(f"cannot write {path}: {error.strerror}") from error


def _run(args: argparse.Namespace) -> int:
    if args.command == "sample":
        _write(args.output, sample(args.dsn, args.seconds, args.limit, _tell))
        _tell(f"wrote {args.output}")
        return 0

    if args.command == "simulate":
        try:
            scenario = cast(Scenario, json.loads(_read(args.scenario)))
        except json.JSONDecodeError as error:
            raise BlastRadiusError(f"{args.scenario} is not valid JSON: {error}") from error
        if args.lock_timeout_ms is not None:
            scenario = with_lock_timeout(scenario, args.lock_timeout_ms)
        if args.retries is not None:
            scenario = {**scenario, "retry": _retry(args)}
        return _predict(args, scenario)

    if not args.dsn:
        raise BlastRadiusError("no shadow database: pass --dsn or set BLASTRADIUS_DSN")
    workload = load_workload(args.workload)
    migration = [batch for path in args.migration for batch in _batches(path, args.autocommit)]
    captured = capture(args.dsn, workload, migration, args.lock_timeout_ms, _retry(args))
    for reason in captured.skipped.values():
        _tell(f"warning: ignored, {reason}")
    if args.command == "check":
        if args.save:
            _write(args.save, json.dumps(captured.scenario, indent=2) + "\n")
        return _predict(args, captured.scenario)

    measured = measure(args.dsn, captured, migration, args.seed, args.lock_timeout_ms)
    # Predict for the client that was measured, not for the application's.
    replayed: Scenario = {
        **captured.scenario,
        "connection_overhead_ms": measured.connection_overhead_ms,
    }
    predicted = simulate(replayed, args.seed)
    print(report.comparison(predicted, measured))
    return 0


def main() -> int:
    # Windows uses a legacy encoding when redirected, which cannot hold our output.
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8")
    args = _parser().parse_args()
    # Stop like Ctrl-C does, so that clones are dropped. CI systems send this.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        return _run(args)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return INTERRUPTED
    except BlastRadiusError as error:
        print(f"error: {error}", file=sys.stderr)
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
