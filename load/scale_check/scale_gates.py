"""Judge one run bundle: absolute gates, then the comparison with the stored baseline.

Verdicts: PASS, FAIL, RETRY (a borderline regression on its first attempt) and INTERRUPTED (a
preempted run, never judged and never stored). Rerunning is the runner's job; this module only
says whether a rerun is wanted.
"""

import copy

import scale_drain
import scale_inputs as inputs
import scale_metrics as metrics

EPS = 1e-9
SCHEMA = "scale-report/1"
PHASE_ORDER = ("hold", "burst")
JOURNEY_SERIES = {"j6": "gateway_overhead_ms", "j7": "relay_overhead_ms"}


class _Gates:
    def __init__(self):
        self.items = []

    def add(self, gate_id, ok, observed, limit, detail="", status=None):
        self.items.append(
            {
                "id": gate_id,
                "status": status or ("pass" if ok else "fail"),
                "observed": observed,
                "limit": limit,
                "detail": detail,
            }
        )


def _pct(part, whole):
    """A share of `whole`. Failures with no requests behind them are all failure, not a rate of zero."""
    return 100.0 * part / whole if whole else (100.0 if part else 0.0)


def _latency_gates(gates, bundle, budgets):
    load = bundle["load"]
    min_samples = budgets["min_samples"]
    ceilings = budgets["latency_p95_ms"]
    under = {}
    for phase in PHASE_ORDER:
        body = load["phases"].get(phase)
        if body is None:
            continue
        under[phase] = [
            r["name"]
            for r in body["requests"]
            if r["class"] != "other" and r["count"] < min_samples
        ]
    for name, by_phase in load.get("series", {}).items():
        for phase, reading in by_phase.items():
            if reading["count"] < min_samples:
                under.setdefault(phase, []).append(name)
    measured = metrics.latency(load, min_samples)
    for phase in PHASE_ORDER:
        for cls in sorted(c for (p, c) in measured if p == phase):
            limit = ceilings.get(cls, {}).get(phase)
            if limit is None:
                continue
            value = measured[(phase, cls)]
            gates.add(
                f"latency.{phase}.{cls}",
                value <= limit + EPS,
                value,
                limit,
                f"worst p95 of the {cls} requests in {phase}",
            )
    hold_gated = [
        k
        for k in measured
        if k[0] == "hold" and ceilings.get(k[1], {}).get("hold") is not None
    ]
    gates.add(
        "coverage.hold_measured",
        bool(hold_gated),
        len(hold_gated),
        ">= 1",
        "latency classes measured with enough samples in the hold",
    )
    journey = bundle["run"]["journey"]
    if journey == "j4":
        fairness = load.get("fairness")
        gates.add(
            "coverage.journey_required",
            fairness is not None,
            fairness is not None,
            True,
            "normal-org and quiet readings",
        )
    elif journey in JOURNEY_SERIES:
        name = JOURNEY_SERIES[journey]
        reading = load.get("series", {}).get(name, {}).get("hold")
        ok = reading is not None and reading["count"] >= min_samples
        gates.add(
            "coverage.journey_required",
            ok,
            ok,
            True,
            f"{name} in the hold with at least {min_samples} samples",
        )
    fairness = load.get("fairness")
    if fairness is not None:
        quiet = fairness["quiet_p95_ms"]
        normal = fairness["normal_p95_ms"]
        limit = budgets["fairness_max_ratio"] * quiet
        gates.add(
            "fairness.normal_vs_quiet",
            quiet > 0 and normal <= limit + EPS,
            normal,
            limit,
            f"normal-org p95 against {budgets['fairness_max_ratio']}x the quiet reading",
        )
    return under


def _error_gates(gates, bundle, budgets):
    errors = budgets["errors"]
    for phase in PHASE_ORDER:
        body = bundle["load"]["phases"].get(phase)
        if body is None:
            continue
        total = sum(r["count"] for r in body["requests"])
        for kind, limit in (
            ("unexpected_5xx", errors["unexpected_5xx_max_pct"]),
            ("unexpected_429", errors["unexpected_429_max_pct"]),
            ("other", errors["unexpected_5xx_max_pct"]),
        ):
            count = sum(r["failures"][kind] for r in body["requests"])
            pct = _pct(count, total)
            gates.add(
                f"errors.{phase}.{kind}",
                pct <= limit + EPS,
                round(pct, 4),
                limit,
                f"{count} of {total} requests",
            )


def _drain_gates(gates, bundle, budgets, sets):
    journey = bundle["run"]["journey"]
    drain = bundle["drain"]
    details = drain["details"]
    gates.add(
        "drain.in_flight",
        drain["in_flight"] == 0,
        drain["in_flight"],
        0,
        "rows outside the finished sets",
    )
    stuck = [c for c in details["checks"] if c["violations"] > 0]
    gates.add(
        "drain.checks",
        not stuck,
        len(stuck),
        0,
        "; ".join(f"{c['name']}={c['violations']}" for c in stuck),
    )
    have_checks = {c["name"] for c in details["checks"]}
    have_infra = {i["name"] for i in details["infra"]}
    absent = [
        n
        for n, c in sets["checks"].items()
        if journey in c["journeys"] and n not in have_checks
    ] + [n for n, js in sets["infra"].items() if journey in js and n not in have_infra]
    gates.add("drain.required_checks", not absent, len(absent), 0, ", ".join(absent))
    nonzero = [i for i in details["infra"] if i["value"] != 0]
    gates.add(
        "drain.infra",
        not nonzero,
        len(nonzero),
        0,
        "; ".join(f"{i['name']}={i['value']}" for i in nonzero),
    )
    gates.add(
        "drain.timed_out", not details["timed_out"], details["timed_out"], False, ""
    )
    limit = budgets["drain"]["timeout_seconds"]
    gates.add(
        "drain.seconds",
        drain["drain_seconds"] <= limit + EPS,
        drain["drain_seconds"],
        limit,
        "seconds from traffic stop to a clean drain",
    )
    if journey in sets["work"]:
        total = metrics.submitted(drain)
        gates.add(
            "work.submitted", total > 0, total, "> 0", "work the journey submitted"
        )
        work = budgets["work"]
        failed = metrics.rate(metrics.failed_unexpected(bundle), drain)
        gates.add(
            "work.failed_pct",
            failed <= work["failed_unexpected_max_pct"] + EPS,
            round(failed, 4),
            work["failed_unexpected_max_pct"],
            "unexpected terminal failures",
        )
        reaped = metrics.rate(drain["reaped_count"], drain)
        gates.add(
            "work.reaped_pct",
            reaped <= work["reaped_max_pct"] + EPS,
            round(reaped, 4),
            work["reaped_max_pct"],
            "work a sweeper reaped or requeued",
        )


def _resource_gates(gates, bundle, budgets):
    res = bundle["resources"]
    limits = budgets["resources"]
    containers = res["containers"]
    killed = [
        c["name"] for c in containers if c["oom_killed"] or c["cgroup_oom_kill"] > 0
    ]
    host_kills = res["host"]["oom_kill_delta"]
    detail = "; ".join(
        part
        for part in (
            ", ".join(killed),
            f"host oom_kill +{host_kills}" if host_kills else "",
        )
        if part
    )
    gates.add(
        "resources.oom",
        not killed and host_kills == 0,
        len(killed) + host_kills,
        0,
        detail,
    )
    restarted = [
        f"{c['name']}={c['restart_count']}"
        for c in containers
        if c["restart_count"] > 0
    ]
    gates.add(
        "resources.restarts", not restarted, len(restarted), 0, ", ".join(restarted)
    )
    pg = res["postgres"]
    gates.add(
        "resources.postgres_total",
        pg["total_connections_peak"] <= limits["postgres_total_connections_max"],
        pg["total_connections_peak"],
        limits["postgres_total_connections_max"],
        "",
    )
    gates.add(
        "resources.postgres_active",
        pg["active_plus_idle_in_tx_peak"] <= limits["postgres_active_idle_tx_max"],
        pg["active_plus_idle_in_tx_peak"],
        limits["postgres_active_idle_tx_max"],
        "active plus idle in transaction",
    )
    ch = res["clickhouse"]
    ch_limit = limits["clickhouse_memory_peak_max_ratio"] * ch["memory_limit_bytes"]
    gates.add(
        "resources.clickhouse_memory",
        ch["memory_peak_bytes"] <= ch_limit + EPS,
        ch["memory_peak_bytes"],
        ch_limit,
        "peak against its share of the container limit",
    )
    gates.add(
        "resources.clickhouse_pool_wait",
        ch["pool_wait_timeouts"] == 0,
        ch["pool_wait_timeouts"],
        0,
        "",
    )
    host = res["host"]
    ram_limit = limits["host_ram_max_ratio"] * host["ram_total_bytes"]
    gates.add(
        "resources.host_ram",
        host["ram_peak_bytes"] <= ram_limit + EPS,
        host["ram_peak_bytes"],
        ram_limit,
        "",
    )
    pinned = res["stack_cores"]["max_seconds_at_or_above_95_pct_during_hold"]
    gates.add(
        "resources.stack_cores",
        pinned <= limits["stack_core_pinned_max_seconds"],
        pinned,
        limits["stack_core_pinned_max_seconds"],
        "longest stretch at or above 95% in the hold",
    )


def _probes(gates, bundle, budgets, baseline):
    numbers = metrics.probe_numbers(bundle)
    if numbers is None:
        return None
    probes = bundle["probes"]
    full = bundle["run"]["mode"] == "full"
    out = dict(numbers)
    out.update(
        route=probes["route"],
        probe_count=probes["probe_count"],
        page_errors=probes["page_errors"],
        probe_under_sampled=bool(
            full and probes["probe_count"] < budgets["probes"]["min_iterations_full"]
        ),
    )
    base = (baseline or {}).get("probes") or {}
    for field, label in (
        ("main_content_p95_ms", "main_content_delta_pct"),
        ("first_click_p95_ms", "first_click_delta_pct"),
    ):
        if isinstance(base.get(field), (int, float)) and base[field] > 0:
            out[label] = (numbers[field] - base[field]) * 100.0 / base[field]
    gates.add(
        "probes.recorded",
        True,
        probes["probe_count"],
        "record only",
        "browser probes do not change the verdict",
        status="record",
    )
    return out


def _regression_gates(gates, bundle, budgets, baseline, attempt):
    reg = budgets["regression"]
    now = metrics.extract(bundle, budgets["min_samples"])
    missing = sorted(
        k
        for k in now
        if k not in baseline["metrics"]
        and (
            k.endswith(".p95_ms")
            or k
            in ("postgres.total_connections_peak", "drain.seconds", "work.reaped_pct")
        )
    )
    for key in sorted(now):
        if key not in baseline["metrics"]:
            continue
        base = float(baseline["metrics"][key])
        cur = now[key]
        gate_id = f"regression.{key}"
        if key.endswith(".p95_ms"):
            delta = cur - base
            pct = (
                delta * 100.0 / base
                if base > 0
                else (float("inf") if delta > 0 else 0.0)
            )
            worse = pct > reg["p95_pct"] + EPS and delta >= reg["p95_floor_ms"] - EPS
            if not worse:
                gates.add(
                    gate_id,
                    True,
                    cur,
                    base,
                    f"{pct:+.1f}% / {delta:+.1f} ms against the baseline",
                )
            elif pct > reg["p95_retry_band_upper_pct"] + EPS or attempt > 1:
                gates.add(
                    gate_id,
                    False,
                    cur,
                    base,
                    f"{pct:+.1f}% / {delta:+.1f} ms against the baseline"
                    + ("" if attempt == 1 else " (still worse on the rerun)"),
                )
            else:
                gates.add(
                    gate_id,
                    False,
                    cur,
                    base,
                    f"{pct:+.1f}% / {delta:+.1f} ms against the baseline: borderline, rerun once",
                    status="retry",
                )
        elif key == "postgres.total_connections_peak":
            pct = (
                (cur - base) * 100.0 / base
                if base > 0
                else (float("inf") if cur > base else 0.0)
            )
            gates.add(
                gate_id,
                pct <= reg["connections_pct"] + EPS,
                cur,
                base,
                f"{pct:+.1f}% against the baseline",
            )
        elif key == "drain.seconds":
            pct = (
                (cur - base) * 100.0 / base
                if base > 0
                else (float("inf") if cur > base else 0.0)
            )
            gates.add(
                gate_id,
                pct <= reg["drain_seconds_pct"] + EPS,
                cur,
                base,
                f"{pct:+.1f}% against the baseline",
            )
        elif key == "work.reaped_pct":
            rise = cur - base
            gates.add(
                gate_id,
                rise <= budgets["work"]["reaped_vs_baseline_max_pp"] + EPS,
                cur,
                base,
                f"{rise:+.3f} points against the baseline",
            )
    if bundle["run"]["mode"] == "full":
        # A number the baseline holds and this run did not measure (a phase left out, or a
        # class under the sample floor) is not a pass: the run cannot be compared.
        for key in sorted(
            k for k in baseline["metrics"] if k.endswith(".p95_ms") and k not in now
        ):
            gates.add(
                f"regression.{key}",
                False,
                "not measured",
                float(baseline["metrics"][key]),
                "in the baseline but not measured in this run (a phase left out, or too few samples)",
            )
    return missing


def _check_baseline(bundle, baseline):
    inputs.validate_baseline(baseline)
    run = bundle["run"]
    if baseline["journey"] != run["journey"]:
        raise inputs.InputError(
            "baseline_mismatch", "the baseline is for a different journey"
        )
    if baseline["implementation"] != run["implementation"]:
        raise inputs.InputError(
            "baseline_mismatch", "the baseline is for a different implementation"
        )


def _skeleton(run, attempt):
    return {
        "schema": SCHEMA,
        "journey": run["journey"],
        "run_id": run["run_id"],
        "head": run["head"],
        "mode": run["mode"],
        "implementation": run["implementation"],
        "version": run["version"],
        "attempt": attempt,
        "verdict": None,
        "storable": True,
        "gates": [],
        "under_sampled": {},
        "probes": None,
        "compared_with_baseline": False,
        "baseline_missing": [],
    }


def evaluate(bundle, budgets, baseline=None, attempt=1):
    """Return the report for `bundle`. Raises InputError for a bundle or baseline it cannot judge."""
    if attempt < 1:
        raise inputs.InputError("bad_value", "attempt must be 1 or more")
    bundle = copy.deepcopy(bundle)
    inputs.validate(bundle)
    report = _skeleton(bundle["run"], attempt)
    if bundle["run"]["outcome"] == "interrupted":
        report.update(verdict="INTERRUPTED", storable=False)
        return report
    if bundle["run"]["outcome"] == "failed":
        report["storable"] = False
        sets = scale_drain.load_sets()
        gates = _Gates()
        reason = (bundle["run"].get("reason") or "").strip()
        gates.add(
            "run.outcome",
            False,
            f"failed (exit {bundle['run']['exit_code']})",
            "completed",
            reason or "the scale runner did not complete",
        )
        if "load" in bundle:
            report["under_sampled"] = _latency_gates(gates, bundle, budgets)
            _error_gates(gates, bundle, budgets)
        if "drain" in bundle:
            _drain_gates(gates, bundle, budgets, sets)
        if "resources" in bundle:
            _resource_gates(gates, bundle, budgets)
        if "probes" in bundle:
            report["probes"] = _probes(gates, bundle, budgets, None)
        report["gates"] = gates.items
        report["verdict"] = "FAIL"
        return report
    if baseline is not None:
        _check_baseline(bundle, baseline)
    sets = scale_drain.load_sets()
    gates = _Gates()
    report["under_sampled"] = _latency_gates(gates, bundle, budgets)
    _error_gates(gates, bundle, budgets)
    _drain_gates(gates, bundle, budgets, sets)
    _resource_gates(gates, bundle, budgets)
    report["probes"] = _probes(gates, bundle, budgets, baseline)
    if baseline is not None:
        report["compared_with_baseline"] = True
        report["baseline_missing"] = _regression_gates(
            gates, bundle, budgets, baseline, attempt
        )
    report["gates"] = gates.items
    statuses = {g["status"] for g in gates.items}
    report["verdict"] = (
        "FAIL" if "fail" in statuses else "RETRY" if "retry" in statuses else "PASS"
    )
    return report


def _md_cell(value):
    return " ".join(str(value).split()).replace("|", "\\|")


def render_markdown(report):
    verdict = report["verdict"]
    lines = [
        f"### Scale: {report['journey']} — {verdict} (attempt {report['attempt']})",
        "",
    ]
    lines.append(
        f"Run `{report['run_id']}` at `{(report['head'] or 'unknown')[:12]}`, {report['implementation'] or 'unlabelled'} {report['mode']} mode."
    )
    lines.append("")
    if verdict == "INTERRUPTED":
        lines.append(
            "The run was cut short (a Spot preemption). It was not judged and is not stored as a pass, a fail or a baseline: run the journey again."
        )
        return "\n".join(lines) + "\n"
    bad = [g for g in report["gates"] if g["status"] in ("fail", "retry")]
    if bad:
        lines += [
            "| gate | result | observed | limit | detail |",
            "|---|---|---|---|---|",
        ]
        for g in bad:
            lines.append(
                f"| {_md_cell(g['id'])} | {_md_cell(g['status'].upper())} | {_md_cell(g['observed'])} | {_md_cell(g['limit'])} | {_md_cell(g['detail'])} |"
            )
        lines.append("")
    else:
        lines += [f"All {len(report['gates'])} gates passed.", ""]
    if verdict == "RETRY":
        lines += [
            "A latency regression is borderline (over +20% and not over +35%). Run this journey once more and check it with `--attempt 2`; it fails if it is still worse.",
            "",
        ]
    if not report["compared_with_baseline"]:
        lines += ["No baseline compared: absolute gates only.", ""]
    if report["baseline_missing"]:
        lines += [
            "Not in the baseline, so not compared: "
            + ", ".join(report["baseline_missing"])
            + ".",
            "",
        ]
    under = {p: n for p, n in report["under_sampled"].items() if n}
    if under:
        lines += [
            "Rows under the sample floor (recorded, not gated): "
            + "; ".join(f"{p}: {', '.join(n)}" for p, n in under.items())
            + ".",
            "",
        ]
    probes = report["probes"]
    if probes:
        lines.append(
            "Browser probes (record only, they never change the verdict): "
            + ", ".join(
                [
                    f"{probes['probe_count']} iterations on `{probes['route']}`",
                    f"main content p95 {probes['main_content_p95_ms']:.0f} ms",
                    f"first click p95 {probes['first_click_p95_ms']:.0f} ms",
                    f"{probes['page_errors']} page errors",
                ]
                + (["too few iterations"] if probes["probe_under_sampled"] else [])
            )
            + "."
        )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
