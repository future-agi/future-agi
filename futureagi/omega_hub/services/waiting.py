"""What waits for a maintainer, and the one email a support day that says so.

Submissions show up in the review queue by themselves. A report or a request to be verified
does not: without this email somebody has to open the page to find it.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime

from django.utils import timezone

from omega_hub import conf
from omega_hub.models import AuditEvent, EmailOutbox, Publisher, Report, Submission
from omega_hub.services import notify, support_hours

# The publisher was asked about a report. The report stays open: asking is a step, not an outcome.
ASKED = "report.publisher_asked"
EMAIL = "waiting"


def asked_at(report_ids) -> dict[str, datetime]:
    """When the publisher was last asked about each of these reports, by report id."""
    return dict(
        AuditEvent.objects.filter(
            action=ASKED,
            target_type="report",
            target_id__in=[str(pk) for pk in report_ids],
        )
        .order_by("at")
        .values_list("target_id", "at")
    )


def oldest_step(reason: str) -> datetime | None:
    """The longest anybody has waited for a maintainer's next step on an open report of this
    reason: from the day it came, or from the last time the publisher was asked."""
    came = dict(
        Report.objects.filter(reason=reason, status=Report.Status.OPEN).values_list(
            "pk", "created_at"
        )
    )
    asked = asked_at(came)
    return min((asked.get(str(pk), at) for pk, at in came.items()), default=None)


def _some(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


def lines() -> list[str]:
    """One line for each kind of open work; none when no report and no request waits."""
    reports = list(
        Report.objects.filter(status=Report.Status.OPEN)
        .order_by("created_at")
        .values_list("pk", "reason", "created_at")
    )
    requests = Publisher.objects.filter(verification_request__isnull=False).count()
    if not reports and not requests:
        return []
    found = []
    if reports:
        # Report.Reason lists the gravest reasons first.
        by_reason = Counter(reason for _, reason, _ in reports)
        reasons = ", ".join(
            f"{by_reason[reason]} {reason}"
            for reason in Report.Reason.values
            if by_reason[reason]
        )
        found.append(
            f"{_some(len(reports), 'report', 'reports')} ({reasons}). "
            f"The oldest came on {reports[0][2]:%Y-%m-%d}."
        )
        if asked := len(asked_at(pk for pk, _, _ in reports)):
            found.append(
                f"{_some(asked, 'of these waits', 'of these wait')} for the publisher, who was asked."
            )
    if requests:
        found.append(
            _some(requests, "publisher asks", "publishers ask") + " to be verified."
        )
    in_review = Submission.objects.filter(status=Submission.Status.IN_REVIEW).count()
    if in_review:
        found.append(
            _some(in_review, "submission waits", "submissions wait") + " in the queue."
        )
    return found


def mail(*, now=None) -> bool:
    """Email the maintainers what waits, once a support day at most. True when an email went out."""
    if not conf.profile_enabled():
        return False
    found = lines()
    if not found:
        return False
    now = now or timezone.now()
    calendar = support_hours.current()
    if not support_hours.is_open(now, calendar):
        return False
    today = now.astimezone(calendar.zone).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if EmailOutbox.objects.filter(template=EMAIL, created_at__gte=today).exists():
        return False
    return notify.waiting(found)
