import uuid

from django.db import models

from tfc.utils.base_model import BaseModel


class ExperimentSchedule(BaseModel):
    """A timetable on an experiment: re-run it and alert on regression.

    ``last_slot_at`` is the start instant of the latest slot already claimed;
    claiming it under a row lock is what makes a slot run at most once.
    ``alerted_run_id`` is the last scheduled run already compared to baseline.
    """

    FREQUENCIES = (("daily", "Daily"), ("weekly", "Weekly"))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    experiment = models.OneToOneField(
        "model_hub.ExperimentsTable",
        on_delete=models.CASCADE,
        related_name="schedule",
    )
    frequency = models.CharField(max_length=10, choices=FREQUENCIES)
    time = models.TimeField(default="09:00")
    weekday = models.PositiveSmallIntegerField(default=0)
    timezone = models.CharField(max_length=64, default="UTC")
    threshold = models.PositiveIntegerField(default=0)
    notification_emails = models.JSONField(default=list, blank=True)
    webhook_url = models.TextField(null=True, blank=True)
    last_slot_at = models.DateTimeField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_run_id = models.UUIDField(null=True, blank=True)
    alerted_run_id = models.UUIDField(null=True, blank=True)

    class Meta(BaseModel.Meta):
        db_table = "model_hub_experiment_schedule"
