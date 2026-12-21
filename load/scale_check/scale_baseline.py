"""The stored baseline for each journey: five clean runs, their median, and the refusals that keep
a noisy or interrupted run out of it.

A baseline is labelled with the implementation and version it was measured on; a run is only ever
compared with a baseline carrying the same implementation label.
"""

import json
import os
import pathlib
import statistics
import tempfile

import scale_gates as gates
import scale_inputs as inputs
import scale_metrics as metrics

SCHEMA = "scale-baseline/1"
EPS = 1e-9
PROBE_FIELDS = ("main_content_p95_ms", "first_click_p95_ms")


class BaselineError(Exception):
    pass


class LockRefused(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _same(values):
    return len(set(values)) == 1


def lock(bundles, budgets, locked_at):
    """Return the baseline for five clean runs, or raise LockRefused with a reason."""
    rules = budgets["baseline"]
    if len(bundles) != rules["runs"]:
        raise LockRefused(
            "wrong_count",
            f"a baseline takes exactly {rules['runs']} runs, got {len(bundles)}",
        )
    for b in bundles:
        if b["run"]["outcome"] == "interrupted":
            raise LockRefused(
                "interrupted_run",
                f"run {b['run']['run_id']} was interrupted; an interrupted run is never a baseline",
            )
    run_ids = [b["run"]["run_id"] for b in bundles]
    if len(set(run_ids)) != len(run_ids):
        raise LockRefused(
            "duplicate_run",
            "a baseline needs five different runs, not one run repeated",
        )
    if not _same(b["run"]["mode"] for b in bundles):
        raise LockRefused("mixed_mode", "the runs are not all full or all smoke runs")
    labels = [
        (b["run"]["journey"], b["run"]["implementation"], b["run"]["version"])
        for b in bundles
    ]
    if not _same(labels):
        raise LockRefused(
            "mixed_labels", "the runs differ in journey, implementation or version"
        )
    journey, implementation, version = labels[0]
    if not implementation or not version:
        raise LockRefused(
            "unlabelled", "a baseline needs the implementation and version labels"
        )
    for b in bundles:
        report = gates.evaluate(b, budgets)
        if report["verdict"] != "PASS":
            bad = ", ".join(
                g["id"]
                for g in report["gates"]
                if g["status"] != "pass" and g["status"] != "record"
            )
            raise LockRefused(
                "failing_run",
                f"run {b['run']['run_id']} does not pass its own gates ({bad})",
            )
    per_run = [metrics.extract(b, budgets["min_samples"]) for b in bundles]
    keys = sorted(set().union(*per_run))
    if any(set(m) != set(keys) for m in per_run):
        raise LockRefused(
            "bad_metrics", "the runs did not measure the same latency classes"
        )
    median = {k: statistics.median(m[k] for m in per_run) for k in keys}
    wide = []
    for k in keys:
        if not k.endswith(".p95_ms"):
            continue
        values = [m[k] for m in per_run]
        spread = (max(values) - min(values)) * 100.0
        if (median[k] > 0 and spread / median[k] > rules["variance_max_pct"] + EPS) or (
            median[k] == 0 and spread > 0
        ):
            wide.append(k)
    if wide:
        raise LockRefused(
            "variance",
            f"p95 spread is over {rules['variance_max_pct']}% of the median for {', '.join(wide)}; fix the VM noise first",
        )
    ceilings = budgets["latency_p95_ms"]
    high = []
    for k in keys:
        if k.startswith("latency."):
            _, phase, cls, _ = k.split(".", 3)
            ceiling = ceilings.get(cls, {}).get(phase)
            if (
                ceiling is not None
                and rules["ratchet_factor"] * median[k] > ceiling + EPS
            ):
                high.append(k)
    if high:
        raise LockRefused(
            "ratchet",
            f"{rules['ratchet_factor']}x the median is over its ceiling for {', '.join(high)}; open a performance ticket, do not raise the ceiling",
        )
    probe_values = {
        f: [b["probes"][f] for b in bundles if b.get("probes")] for f in PROBE_FIELDS
    }
    probes = {
        f: statistics.median(v)
        for f, v in probe_values.items()
        if len(v) == len(bundles)
    }
    return {
        "schema": SCHEMA,
        "journey": journey,
        "implementation": implementation,
        "version": version,
        "locked_at": locked_at,
        "runs": [b["run"]["run_id"] for b in bundles],
        "metrics": median,
        "probes": probes,
    }


def path_for(directory, journey):
    if journey not in inputs.JOURNEYS:
        raise BaselineError("a baseline is filed under one of the known journeys")
    return pathlib.Path(directory) / f"{journey}.json"


def save(directory, baseline):
    """Write the file whole or not at all: a half-written baseline would be read as a real one."""
    path = path_for(directory, baseline["journey"])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(baseline, indent=2, sort_keys=True) + "\n"
    handle, scrap = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w") as out:
            out.write(text)
        os.replace(scrap, path)
    except BaseException:
        pathlib.Path(scrap).unlink(missing_ok=True)
        raise
    return path


def load(directory, journey):
    path = path_for(directory, journey)
    if not path.is_file():
        return None
    try:
        found = json.loads(path.read_text())
    except ValueError:
        raise BaselineError(f"{path.name} is not valid JSON") from None
    except OSError:
        raise BaselineError(f"{path.name} could not be read") from None
    if not isinstance(found, dict) or found.get("schema") != SCHEMA:
        raise BaselineError(f"{path.name} must be {SCHEMA}")
    if found.get("journey") != journey:
        raise BaselineError(f"{path.name} is for another journey")
    try:
        inputs.validate_baseline(found)
    except inputs.InputError as exc:
        raise BaselineError(f"{path.name}: {exc.message}") from None
    return found
