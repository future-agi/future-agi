"""The flat numbers a baseline stores and a regression compares.

Keys: latency.<phase>.<class>.p95_ms, postgres.total_connections_peak, drain.seconds,
work.failed_pct, work.reaped_pct.
"""

from scale_inputs import PHASES, SERIES

DEFAULT_MIN_SAMPLES = 20


def submitted(drain):
    return drain["in_flight"] + drain["total_terminal"]


def rate(part, drain):
    total = submitted(drain)
    return 100.0 * part / total if total else 0.0


def latency(load, min_samples):
    """{(phase, class): worst p95 among rows and series with enough samples}."""
    out = {}
    for phase in PHASES:
        body = load["phases"].get(phase)
        if body is None:
            continue
        for row in body["requests"]:
            if row["class"] == "other" or row["count"] < min_samples:
                continue
            key = (phase, row["class"])
            out[key] = max(out.get(key, 0.0), float(row["p95_ms"]))
    for name, by_phase in load.get("series", {}).items():
        for phase, reading in by_phase.items():
            if reading["count"] >= min_samples:
                out[(phase, SERIES[name])] = float(reading["p95_ms"])
    return out


def failed_unexpected(bundle):
    """Failed work less the failures the run was told to cause on purpose."""
    intended = bundle["run"].get("intentional_failures", 0)
    return max(0, bundle["drain"]["failed_count"] - intended)


def extract(bundle, min_samples=DEFAULT_MIN_SAMPLES):
    out = {}
    for (phase, cls), p95 in latency(bundle["load"], min_samples).items():
        out[f"latency.{phase}.{cls}.p95_ms"] = p95
    drain = bundle["drain"]
    out["postgres.total_connections_peak"] = float(
        bundle["resources"]["postgres"]["total_connections_peak"]
    )
    out["drain.seconds"] = float(drain["drain_seconds"])
    out["work.failed_pct"] = rate(failed_unexpected(bundle), drain)
    out["work.reaped_pct"] = rate(drain["reaped_count"], drain)
    return out


def probe_numbers(bundle):
    probes = bundle.get("probes")
    if probes is None:
        return None
    return {
        "main_content_p95_ms": float(probes["main_content_p95_ms"]),
        "first_click_p95_ms": float(probes["first_click_p95_ms"]),
    }
