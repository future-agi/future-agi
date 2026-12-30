"""Run the TrajectDB scale suites against a real server binary.

    python3 tests/trajectdb_scale/runner.py --profile ci
    python3 tests/trajectdb_scale/runner.py --profile scale --suite S-03
    python3 tests/trajectdb_scale/runner.py --profile full --suite S-01 --set S-01.spans=5000000

Each suite writes ``results/<profile>/<suite>.json``
as soon as it ends. Exit code 0: every gate passed. 1: a gate failed or a
suite stopped. 2: wrong usage or an unusable host.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import scenarios  # noqa: E402
from harness import HarnessError, Result, apply_limits, binary_version, find_binary, install_signal_cleanup, prepare_template, refuse_unhealthy_host  # noqa: E402
from profiles import LIMITS, PROFILES  # noqa: E402


def run_suite(suite: str, profile: str, binary: str, overrides: Optional[Dict[str, Any]] = None, out: Optional[Path] = None) -> Dict[str, Any]:
    """Run one suite and return, and optionally save, its result."""
    module = scenarios.load(suite)
    config = copy.deepcopy(PROFILES[profile][suite])
    config.update(overrides or {})
    result = Result(suite, module.TITLE, profile, config)
    result.metrics["server"] = {"version": binary_version(binary), "binary": binary}
    try:
        module.run(result, config, binary)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:  # the suite's own error is a failed run, not a crash of the others
        result.error = f"{type(exc).__name__}: {exc}"
        result.log(traceback.format_exc())
    payload = result.as_dict()
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{suite}.json").write_text(json.dumps(payload, indent=1, default=str) + "\n")
    failed = [g["name"] for g in payload["gates"] if not g["ok"]]
    result.log(f"{'PASSED' if payload['passed'] else 'FAILED'} in {payload['seconds']}s; {len(payload['gates'])} gates, failed: {failed or 'none'}")
    return payload


def start_suites(suites: List[str], profile: str, binary: str, overrides: Dict[str, Dict[str, Any]], out: Path, limits: Optional[Dict[str, float]] = None) -> Dict[str, "Future[Dict[str, Any]]"]:
    """Start the suites and return their futures.

    One server at a time, unless ``TRAJECTDB_SCALE_JOBS`` allows more. Only
    the small ``ci`` servers may overlap: they mostly wait for disk syncs.
    """
    jobs = int(os.environ.get("TRAJECTDB_SCALE_JOBS", "1")) if profile == "ci" else 1
    pool = ThreadPoolExecutor(jobs)
    apply_limits(LIMITS[profile])
    apply_limits(limits or {})
    refuse_unhealthy_host()
    if profile == "ci":
        prepare_template(binary)

    def one(suite: str) -> Dict[str, Any]:
        host = refuse_unhealthy_host()
        print(f"== {suite} ({profile})  load {host['load_1m_5m_15m']}  free memory {host['memory_free_percent']}%", flush=True)
        return run_suite(suite, profile, binary, overrides.get(suite), out)

    futures = {suite: pool.submit(one, suite) for suite in suites}
    pool.shutdown(wait=False)
    return futures


def parse_overrides(items: List[str]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for item in items:
        target, separator, value = item.partition("=")
        suite, dot, key = target.partition(".")
        if not separator or not dot or suite not in scenarios.SUITES or key not in PROFILES["ci"][suite]:
            raise SystemExit(f"--set takes SUITE.KEY=JSON with a known key, not {item!r}")
        out.setdefault(suite, {})[key] = json.loads(value)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", choices=sorted(PROFILES), default="ci")
    parser.add_argument("--suite", action="append", choices=sorted(scenarios.SUITES), help="repeatable; default is all")
    parser.add_argument("--binary", help="trajectdb binary; default TRAJECTDB_BIN, then ../bin/trajectdb")
    parser.add_argument("--out", type=Path, default=HERE / "results", help="folder for the result files")
    parser.add_argument("--max-query-memory-mb", type=int, help="server limit per query; default depends on the profile")
    parser.add_argument("--memory-limit-gb", type=float, help="the harness stops a server that uses more")
    parser.add_argument("--min-disk-gb", type=float, help="the harness stops when less disk is free")
    parser.add_argument("--set", action="append", default=[], metavar="S-01.spans=1000", help="override one size")
    args = parser.parse_args(argv)
    install_signal_cleanup()
    overrides = parse_overrides(args.set)
    limits = {"max_query_memory_mb": args.max_query_memory_mb, "memory_limit_gb": args.memory_limit_gb, "min_disk_gb": args.min_disk_gb}
    try:
        binary = find_binary(args.binary)
        running = start_suites(args.suite or sorted(scenarios.SUITES), args.profile, binary, overrides, args.out / args.profile, limits)
        failed = [suite for suite, future in running.items() if not future.result()["passed"]]
    except HarnessError as exc:
        print(f"cannot run: {exc}", file=sys.stderr)
        return 2
    print(f"== {'all suites passed' if not failed else 'FAILED: ' + ', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
