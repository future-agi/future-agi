"""What is left to do for a deleted project, kept until it is done."""

from django.db import models


class ProjectRetirement(models.Model):
    """One deleted project whose traces, spans, evaluations and scores are
    still being marked deleted (``tracer.services.project_retirement``).

    The row is written in the transaction that deletes the project, so the
    work is lost only if the deletion is. It stays as the record of when the
    work finished. The ids are plain: the row outlives its project, and a
    foreign key would put a constraint on it.
    """

    project_id = models.UUIDField(primary_key=True)
    organization_id = models.UUIDField()
    # When the project was deleted. What was stored later is left alone.
    cutoff = models.DateTimeField()
    # Whether ClickHouse holds rows of the project. Then the work waits while
    # ClickHouse cannot be read. Postgres is always looked at.
    needs_clickhouse = models.BooleanField(default=True)
    # Where the pass in progress stands; see the service for its keys.
    progress = models.JSONField(default=dict, blank=True)
    # The steps of the last pass that left rows live because another project,
    # or another organization, may own them. While there is one, the work is
    # not finished.
    unresolved = models.JSONField(default=list, blank=True)
    # Failed tries in a row, which space out the next one.
    attempts = models.PositiveIntegerField(default=0)
    # Taken at this time or later. Taking it moves it past the time one try
    # may last, so a try lost with its worker is repeated.
    due_at = models.DateTimeField()
    # Set after a pass that found nothing. The ClickHouse copies of evaluations
    # and scores follow Postgres on their own and are not part of it.
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "tracer_project_retirement"
        indexes = [
            models.Index(
                fields=["due_at"],
                condition=models.Q(finished_at__isnull=True),
                name="project_retirement_due_idx",
            ),
        ]
