#!/usr/bin/env python3
"""Judge scale runs, lock baselines, and read the drain.

    scale_check.py check RUN_DIR [--baseline-dir D] [--attempt N] [--out D] [--budgets F]
    scale_check.py lock RUN_DIR x5 [--baseline-dir D] [--now ISO] [--replace]
    scale_check.py drain --journey J --config FILE --out FILE

Exit codes: 0 PASS, 1 FAIL, 2 RETRY (run the journey once more and check with --attempt 2),
3 the bundle or arguments could not be read, 4 a baseline lock was refused, 5 the drain adapter
could not read something, 75 INTERRUPTED (a preempted run: not judged, never stored).

Standard library only; no Django, no product imports.
"""

import argparse
import datetime
import http.client
import importlib
import json
import pathlib
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

baseline = importlib.import_module("scale_baseline")
scale_budgets = importlib.import_module("scale_budgets")
drain = importlib.import_module("scale_drain")
gates = importlib.import_module("scale_gates")
inputs = importlib.import_module("scale_inputs")

EXIT = {"PASS": 0, "FAIL": 1, "RETRY": 2, "INTERRUPTED": 75}
INPUT_ERROR, LOCK_REFUSED, DRAIN_ERROR = 3, 4, 5
DEFAULT_BASELINES = HERE / "baselines"


def _err(text):
    print(text, file=sys.stderr)


def _why(exc):
    """What went wrong, for a message: our own text, or only the kind of system error."""
    if isinstance(exc, OSError):
        return (
            f"{type(exc).__name__} on {pathlib.Path(exc.filename).name}"
            if exc.filename
            else type(exc).__name__
        )
    return str(exc)


def cmd_check(args):
    if args.attempt < 1:
        _err("input_error: --attempt must be 1 or more")
        return INPUT_ERROR
    try:
        budgets = scale_budgets.load(args.budgets)
        bundle = inputs.load_bundle(args.run_dir)
        stored = None
        if bundle["run"]["outcome"] != "interrupted":
            stored = baseline.load(args.baseline_dir, bundle["run"]["journey"])
        report = gates.evaluate(bundle, budgets, baseline=stored, attempt=args.attempt)
    except inputs.InputError as exc:
        _err(f"input_error: {exc}")
        return INPUT_ERROR
    except (baseline.BaselineError, ValueError, OSError) as exc:
        _err(f"input_error: {_why(exc)}")
        return INPUT_ERROR
    text = gates.render_markdown(report)
    out = pathlib.Path(args.out or args.run_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n"
        )
        (out / "report.md").write_text(text)
    except OSError as exc:
        _err(f"input_error: {_why(exc)}")
        return INPUT_ERROR
    print(text, end="")
    return EXIT[report["verdict"]]


def cmd_lock(args):
    try:
        budgets = scale_budgets.load(args.budgets)
        bundles = [inputs.load_bundle(d) for d in args.run_dirs]
        locked = baseline.lock(
            bundles,
            budgets,
            args.now
            or datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        )
    except inputs.InputError as exc:
        _err(f"input_error: {exc}")
        return INPUT_ERROR
    except baseline.LockRefused as exc:
        _err(f"lock_refused: {exc}")
        return LOCK_REFUSED
    except (ValueError, OSError) as exc:
        _err(f"input_error: {_why(exc)}")
        return INPUT_ERROR
    target = baseline.path_for(args.baseline_dir, locked["journey"])
    if target.exists() and not args.replace:
        _err(
            f"lock_refused: {target.name} already exists; pass --replace to overwrite it"
        )
        return LOCK_REFUSED
    try:
        written = baseline.save(args.baseline_dir, locked)
    except OSError as exc:
        _err(f"input_error: {_why(exc)}")
        return INPUT_ERROR
    print(f"wrote {written}")
    return 0


def cmd_drain(args, runner, opener, clock, sleep):
    try:
        config = drain.validate_config(
            json.loads(pathlib.Path(args.config).read_text())
        )
        sources = {name: list(argv) for name, argv in config["infra_commands"].items()}
        if config.get("daytona_url"):
            sources["mock_daytona_active_sandboxes"] = drain.mock_daytona_reader(
                config["daytona_url"], opener
            )
        fetch = drain.PsqlFetcher(config["psql"], runner, sources)
        result = drain.poll_until_drained(
            lambda: drain.collect(
                args.journey,
                config["orgs"],
                fetch,
            ),
            clock,
            sleep,
            timeout=config.get("timeout_seconds", 300),
        )
        out = pathlib.Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    except (drain.DrainError, ValueError) as exc:
        _err(f"drain adapter stopped: {exc}")
        return DRAIN_ERROR
    except (
        OSError,
        subprocess.SubprocessError,
        http.client.HTTPException,
        KeyError,
    ) as exc:
        # Only the kind of failure: the text of one of these can carry a command's arguments.
        _err(f"drain adapter stopped: {type(exc).__name__}")
        return DRAIN_ERROR
    print(
        f"wrote {args.out}: in_flight={result['in_flight']} timed_out={result['details']['timed_out']}"
    )
    return 0


def parser():
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("check")
    c.add_argument("run_dir")
    c.add_argument("--baseline-dir", default=str(DEFAULT_BASELINES))
    c.add_argument("--attempt", type=int, default=1)
    c.add_argument("--out")
    c.add_argument("--budgets")
    k = sub.add_parser("lock")
    k.add_argument("run_dirs", nargs="+")
    k.add_argument("--baseline-dir", default=str(DEFAULT_BASELINES))
    k.add_argument("--now")
    k.add_argument("--replace", action="store_true")
    k.add_argument("--budgets")
    d = sub.add_parser("drain")
    d.add_argument("--journey", required=True)
    d.add_argument("--config", required=True)
    d.add_argument("--out", required=True)
    return p


def main(argv=None, runner=None, opener=None, clock=None, sleep=None):
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        return INPUT_ERROR if exc.code else 0
    if args.command == "check":
        return cmd_check(args)
    if args.command == "lock":
        return cmd_lock(args)
    return cmd_drain(
        args,
        runner or drain.run_command,
        opener or drain.fetch_url,
        clock or time.monotonic,
        sleep or time.sleep,
    )


if __name__ == "__main__":
    sys.exit(main())
