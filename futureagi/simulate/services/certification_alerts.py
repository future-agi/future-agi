"""Pure Slack alert planner and secret-safe allow-listed renderer for certification.

Design (no Django, no Slack SDK imports):
- ``campaign_started`` goes out immediately as one line.
- First blocking failure sends immediately (early warning).
- Subsequent blocking failures are held and emitted as one digest every
  ``digest_interval_seconds`` (default 600 s) or flushed with the final summary.
- When ``failed >= storm_min_failures`` and ``failed / finished >= storm_failure_ratio``,
  a single storm message ("release likely broken") replaces further per-case digests
  until the final summary.
- Quarantined cases (``known_issue``) never emit per-case pings; they appear in the
  final summary (and are flagged "fixed? remove quarantine" if they pass).
- Rendering uses a strict allow-list of structured fields — never free-text errors.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

DEFAULT_DIGEST_INTERVAL_SECONDS = 600
DEFAULT_STORM_MIN_FAILURES = 5
DEFAULT_STORM_FAILURE_RATIO = 0.5


@dataclass(frozen=True)
class PendingRow:
    row_id: str
    event_kind: str
    case_key: str | None
    lane: str | None
    created_at: datetime
    payload: Mapping[str, Any] = field(default_factory=dict)
    quarantined: bool = False


@dataclass(frozen=True)
class CampaignStats:
    campaign_id: str
    suite_key: str
    tier: str
    deployment_id: str
    cases_total: int
    cases_completed: int
    cases_failed: int
    cases_canceled: int = 0
    storm_already_sent: bool = False
    first_failure_already_sent: bool = False
    case_outcomes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class AlertConfig:
    digest_interval_seconds: int = DEFAULT_DIGEST_INTERVAL_SECONDS
    storm_min_failures: int = DEFAULT_STORM_MIN_FAILURES
    storm_failure_ratio: float = DEFAULT_STORM_FAILURE_RATIO

    @classmethod
    def from_suite_defaults(cls, defaults: Mapping[str, Any] | None) -> AlertConfig:
        alerts = (defaults or {}).get("alerts") or {}
        return cls(
            digest_interval_seconds=int(
                alerts.get("digest_interval_seconds", DEFAULT_DIGEST_INTERVAL_SECONDS)
            ),
            storm_min_failures=int(
                alerts.get("storm_min_failures", DEFAULT_STORM_MIN_FAILURES)
            ),
            storm_failure_ratio=float(
                alerts.get("storm_failure_ratio", DEFAULT_STORM_FAILURE_RATIO)
            ),
        )


@dataclass(frozen=True)
class SlackMessage:
    kind: str
    text: str
    acknowledge_row_ids: tuple[str, ...]


def _safe_str(value: Any, limit: int = 120) -> str:
    if value is None:
        return ""
    return str(value).replace("\n", " ").strip()[:limit]


def _classify_vs_previous(
    current: Mapping[str, Mapping[str, Any]],
    previous: Mapping[str, str],
) -> dict[str, list[str]]:
    new_regressions: list[str] = []
    still_failing: list[str] = []
    quarantined_failed: list[str] = []
    quarantined_fixed: list[str] = []
    newly_fixed: list[str] = []

    for case_key in sorted(current):
        info = current[case_key]
        state = str(info.get("state") or "")
        quarantined = bool(info.get("quarantined"))
        prev_state = previous.get(case_key)

        if quarantined:
            if state == "completed":
                quarantined_fixed.append(case_key)
            elif state == "failed":
                quarantined_failed.append(case_key)
            continue

        if state == "failed":
            if prev_state == "completed":
                new_regressions.append(case_key)
            else:
                still_failing.append(case_key)
        elif state == "completed" and prev_state == "failed":
            newly_fixed.append(case_key)

    return {
        "new_regressions": new_regressions,
        "still_failing": still_failing,
        "quarantined_failed": quarantined_failed,
        "quarantined_fixed": quarantined_fixed,
        "newly_fixed": newly_fixed,
    }


def _render_started(stats: CampaignStats, row: PendingRow) -> str:
    selection = row.payload.get("selection") or {}
    sel_parts = []
    if selection.get("lanes"):
        sel_parts.append(
            "lanes=" + ",".join(_safe_str(x, 40) for x in selection["lanes"])
        )
    if selection.get("case_keys"):
        sel_parts.append(f"selected={len(selection['case_keys'])}")
    sel_suffix = f" ({' '.join(sel_parts)})" if sel_parts else ""
    return (
        f"[certification] started suite={_safe_str(stats.suite_key, 64)} "
        f"tier={_safe_str(stats.tier, 16)} cases={stats.cases_total}{sel_suffix} "
        f"deployment={_safe_str(stats.deployment_id, 128)} campaign={_safe_str(stats.campaign_id, 64)}"
    )[:1500]


def _render_first_failure(stats: CampaignStats, row: PendingRow) -> str:
    fclass = _safe_str(row.payload.get("failure_class") or "unknown", 32)
    code = _safe_str(row.payload.get("code") or "", 64)
    lane = _safe_str(row.lane or "", 40)
    parts = [
        f"[certification] first_failure campaign={_safe_str(stats.campaign_id, 64)}",
        f"tier={_safe_str(stats.tier, 16)}",
        f"case={_safe_str(row.case_key, 80)}",
    ]
    if lane:
        parts.append(f"lane={lane}")
    parts.append(f"class={fclass}")
    if code:
        parts.append(f"code={code}")
    return " ".join(parts)[:1500]


def _render_digest(stats: CampaignStats, rows: Sequence[PendingRow]) -> str:
    by_class = Counter(
        _safe_str(r.payload.get("failure_class") or "unknown", 32) for r in rows
    )
    class_summary = ", ".join(f"{k} x{v}" for k, v in sorted(by_class.items()))
    cases = ", ".join(_safe_str(r.case_key, 64) for r in rows[:10] if r.case_key)
    extra = f" (+{len(rows) - 10} more)" if len(rows) > 10 else ""
    return (
        f"[certification] failure_digest campaign={_safe_str(stats.campaign_id, 64)} "
        f"tier={_safe_str(stats.tier, 16)} count={len(rows)} ({class_summary}) "
        f"cases={cases}{extra}"
    )[:1500]


def _render_storm(stats: CampaignStats, rows: Sequence[PendingRow]) -> str:
    finished = stats.cases_completed + stats.cases_failed + stats.cases_canceled
    by_class = Counter(
        _safe_str(r.payload.get("failure_class") or "unknown", 32) for r in rows
    )
    class_summary = ", ".join(f"{k} x{v}" for k, v in sorted(by_class.items()))
    return (
        f"[certification] STORM release likely broken: "
        f"{stats.cases_failed}/{finished} failed "
        f"campaign={_safe_str(stats.campaign_id, 64)} tier={_safe_str(stats.tier, 16)} "
        f"deployment={_safe_str(stats.deployment_id, 128)} ({class_summary})"
    )[:1500]


def _render_summary(
    stats: CampaignStats,
    summary_row: PendingRow,
    previous_outcomes: Mapping[str, str],
) -> str:
    state = _safe_str(summary_row.payload.get("state") or "completed", 32)
    duration_s = summary_row.payload.get("duration_seconds")
    cost_usd = summary_row.payload.get("harness_cost_usd")
    unpriced = summary_row.payload.get("unpriced_turns")

    lane_counts: dict[str, list[int]] = {}
    for info in stats.case_outcomes.values():
        lane = _safe_str(info.get("lane") or "default", 40)
        bucket = lane_counts.setdefault(lane, [0, 0])
        if info.get("state") == "completed":
            bucket[0] += 1
        elif info.get("state") == "failed":
            bucket[1] += 1

    classified = _classify_vs_previous(stats.case_outcomes, previous_outcomes)
    lines = [
        f"[certification] summary state={state} suite={_safe_str(stats.suite_key, 64)} "
        f"tier={_safe_str(stats.tier, 16)} deployment={_safe_str(stats.deployment_id, 128)} "
        f"passed={stats.cases_completed} failed={stats.cases_failed} "
        f"canceled={stats.cases_canceled} total={stats.cases_total}"
    ]
    if lane_counts:
        lane_bits = [
            f"{lane}:{ok}/{ok + fail}"
            for lane, (ok, fail) in sorted(lane_counts.items())
        ]
        lines.append("lanes: " + " ".join(lane_bits))
    if classified["new_regressions"]:
        lines.append(
            "new_regressions: " + ", ".join(classified["new_regressions"][:15])
        )
    if classified["still_failing"]:
        lines.append("still_failing: " + ", ".join(classified["still_failing"][:15]))
    if classified["newly_fixed"]:
        lines.append("fixed: " + ", ".join(classified["newly_fixed"][:15]))
    if classified["quarantined_failed"]:
        lines.append(
            f"quarantined_failed({len(classified['quarantined_failed'])}): "
            + ", ".join(classified["quarantined_failed"][:10])
        )
    if classified["quarantined_fixed"]:
        lines.append(
            "fixed_remove_quarantine: "
            + ", ".join(classified["quarantined_fixed"][:10])
        )
    expiring_auth = summary_row.payload.get("authorization_expiring")
    if isinstance(expiring_auth, list) and expiring_auth:
        safe_expiring = [_safe_str(item, 64) for item in expiring_auth[:10] if item]
        if safe_expiring:
            lines.append("authorization_expiring_60d: " + ", ".join(safe_expiring))
    meta_bits = []
    if duration_s is not None:
        meta_bits.append(f"duration_s={duration_s}")
    if cost_usd is not None:
        meta_bits.append(f"cost_usd={cost_usd}")
    if unpriced:
        meta_bits.append(f"unpriced_turns={unpriced}")
    if meta_bits:
        lines.append(" ".join(meta_bits))
    return "\n".join(lines)[:2500]


def plan_delivery(
    pending_rows: Sequence[PendingRow],
    campaign_stats: CampaignStats,
    previous_outcomes: Mapping[str, str],
    last_case_digest_at: datetime | None,
    now: datetime,
    config: AlertConfig | None = None,
) -> tuple[list[SlackMessage], tuple[str, ...]]:
    """Plan Slack messages to send now and any quarantined rows to silently ack.

    Returns ``(messages_to_send, silent_ack_row_ids)``.
    """
    cfg = config or AlertConfig()
    messages: list[SlackMessage] = []
    silent_acks: list[str] = []

    started_rows: list[PendingRow] = []
    summary_rows: list[PendingRow] = []
    blocking_rows: list[PendingRow] = []
    exploratory_rows: list[PendingRow] = []

    for row in pending_rows:
        if row.event_kind == "campaign_started":
            started_rows.append(row)
        elif row.event_kind in ("campaign_completed", "campaign_canceled"):
            summary_rows.append(row)
        elif row.event_kind == "blocking_failure":
            if row.quarantined:
                silent_acks.append(row.row_id)
            else:
                blocking_rows.append(row)
        else:
            if row.quarantined:
                silent_acks.append(row.row_id)
            else:
                exploratory_rows.append(row)

    for row in started_rows:
        messages.append(
            SlackMessage(
                kind="campaign_started",
                text=_render_started(campaign_stats, row),
                acknowledge_row_ids=(row.row_id,),
            )
        )

    if summary_rows:
        # Final summary acknowledges every remaining pending row cleanly.
        summary = summary_rows[-1]
        all_remaining = tuple(
            r.row_id for r in (*summary_rows, *blocking_rows, *exploratory_rows)
        )
        messages.append(
            SlackMessage(
                kind="campaign_summary",
                text=_render_summary(campaign_stats, summary, previous_outcomes),
                acknowledge_row_ids=all_remaining,
            )
        )
        return messages, tuple(silent_acks)

    # Storm check (evaluated against finished count across non-quarantined failures).
    finished = (
        campaign_stats.cases_completed
        + campaign_stats.cases_failed
        + campaign_stats.cases_canceled
    )
    storm_triggered = (
        finished > 0
        and campaign_stats.cases_failed >= cfg.storm_min_failures
        and (campaign_stats.cases_failed / finished) >= cfg.storm_failure_ratio
    )
    if storm_triggered:
        if not campaign_stats.storm_already_sent and blocking_rows:
            messages.append(
                SlackMessage(
                    kind="storm",
                    text=_render_storm(campaign_stats, blocking_rows),
                    acknowledge_row_ids=tuple(r.row_id for r in blocking_rows),
                )
            )
        else:
            # Storm already sent: suppress further per-case digests until summary.
            silent_acks.extend(r.row_id for r in blocking_rows)
    elif blocking_rows:
        if not campaign_stats.first_failure_already_sent:
            first = blocking_rows[0]
            messages.append(
                SlackMessage(
                    kind="first_failure",
                    text=_render_first_failure(campaign_stats, first),
                    acknowledge_row_ids=(first.row_id,),
                )
            )
            rest = blocking_rows[1:]
            if rest and (
                last_case_digest_at is None
                or now - last_case_digest_at
                >= timedelta(seconds=cfg.digest_interval_seconds)
            ):
                messages.append(
                    SlackMessage(
                        kind="failure_digest",
                        text=_render_digest(campaign_stats, rest),
                        acknowledge_row_ids=tuple(r.row_id for r in rest),
                    )
                )
        elif last_case_digest_at is None or now - last_case_digest_at >= timedelta(
            seconds=cfg.digest_interval_seconds
        ):
            messages.append(
                SlackMessage(
                    kind="failure_digest",
                    text=_render_digest(campaign_stats, blocking_rows),
                    acknowledge_row_ids=tuple(r.row_id for r in blocking_rows),
                )
            )

    if exploratory_rows and (
        last_case_digest_at is None
        or now - last_case_digest_at >= timedelta(seconds=cfg.digest_interval_seconds)
    ):
        cases = ", ".join(
            _safe_str(r.case_key, 64) for r in exploratory_rows[:10] if r.case_key
        )
        messages.append(
            SlackMessage(
                kind="exploratory_digest",
                text=(
                    f"[certification] exploratory_eval_alert campaign={_safe_str(campaign_stats.campaign_id, 64)} "
                    f"count={len(exploratory_rows)} cases={cases}"
                )[:1500],
                acknowledge_row_ids=tuple(r.row_id for r in exploratory_rows),
            )
        )

    return messages, tuple(silent_acks)
