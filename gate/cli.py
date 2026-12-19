import argparse
import logging
import os
import sys
import tempfile
from decimal import DecimalException
from pathlib import Path

from sqlglot.errors import SqlglotError

from .engine import evaluate
from .policy import RunnerError
from .report import artifacts


class GateParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(3, "Invalid command arguments. See --help.\n")


def main(argv=None):
    parser = GateParser(
        description="QueryTroll · Offline dbt + Snowflake and BigQuery SQL cost gate"
    )
    parser.add_argument(
        "--engine",
        choices=("snowflake", "bigquery"),
        help="Defaults to the dbt adapter, then metadata engine or snowflake",
    )
    for name in ("manifest", "metadata"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("base-manifest", "diff", "project"):
        parser.add_argument("--" + name, type=Path)
    parser.add_argument("--changed", action="append", default=[], metavar="MODEL_PATH")
    parser.add_argument("--output", type=Path, default=Path("private-reports"))
    parser.add_argument("--label", default="Local review")
    parser.add_argument("--mode", choices=("advisory",), default="advisory")
    parser.add_argument("--table-stats", type=Path, help="Local table_stats.json")
    parser.set_defaults(plan="free", repo=[], entitlement=None, policy=None,
                        exceptions=None, monthly_budget=None, per_run_budget=None)
    parser.add_argument(
        "--correctness",
        action="store_true",
        help="Enable Snowflake silent-correctness SQL rules (SCG010-SCG012) alongside cost rules",
    )
    args = parser.parse_args(argv)
    logging.getLogger("sqlglot").disabled = True
    try:
        report = evaluate(args)
        examples = Path(__file__).resolve().parents[1] / "examples"
        demo = args.manifest.resolve() == examples / "manifest.json" and not args.repo
        files = artifacts(report, args.label, demo=demo)
        args.output.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=args.output) as folder:
            for name, text in files.items():
                file = Path(folder) / name
                file.write_text(text, encoding="utf-8")
                file.chmod(0o600)
                os.replace(file, args.output / name)
    except (
        ValueError,
        TypeError,
        OSError,
        LookupError,
        DecimalException,
        SqlglotError,
        AttributeError,
        RecursionError,
        OverflowError,
    ) as exc:
        if isinstance(exc, RunnerError):
            reason = str(exc)
        elif os.getenv("GITHUB_ACTION_PATH") or os.getenv("GITHUB_ACTIONS"):
            reason = "invalid input or output"
        elif type(exc) is ValueError and str(exc).isprintable() and len(str(exc)) < 80:
            reason = str(exc)
        elif isinstance(exc, FileNotFoundError) and exc.filename:
            reason = f"missing file: {Path(exc.filename).name}"[:79]
        else:
            reason = type(exc).__name__
        print("Gate input or output error (" + reason + "). No verdict.", file=sys.stderr)
        return 3
    if report.get("license_warning"):
        # stderr only: the Action parses the exact stdout verdict line.
        prefix = "::warning title=QueryTroll license::" if os.getenv("GITHUB_ACTIONS") else ""
        print(prefix + "QueryTroll warning: " + report["license_warning"], file=sys.stderr)
    print("QueryTroll " + report["status"])
    return report["exit_code"]
