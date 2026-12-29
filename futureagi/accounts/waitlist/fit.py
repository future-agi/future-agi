"""Fit score for ordering the waitlist queue. Never returned by any API."""

from accounts.models.waitlist import WaitlistEntry, WaitlistNeededBy, WaitlistStage

WORK_EMAIL_WEIGHT = 3
PRODUCTION_WEIGHT = 2
THIS_WEEK_WEIGHT = 1


def fit_score(entry: WaitlistEntry) -> int:
    return (
        (WORK_EMAIL_WEIGHT if entry.work_email else 0)
        + (PRODUCTION_WEIGHT if entry.stage == WaitlistStage.PRODUCTION else 0)
        + (THIS_WEEK_WEIGHT if entry.needed_by == WaitlistNeededBy.THIS_WEEK else 0)
    )
