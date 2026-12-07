from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models.fields.json import KeyTextTransform


class Migration(migrations.Migration):
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction, and lets event
    # ingestion keep inserting into simulate_hosted_harness_event while building.
    atomic = False

    dependencies = [
        ("simulate", "0157_live_view_event_ingestion"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="hostedharnessevent",
            index=models.Index(
                fields=["attempt", "live_seq"],
                condition=models.Q(live_seq__isnull=False),
                name="idx_hevent_attempt_live_seq",
            ),
        ),
        AddIndexConcurrently(
            model_name="hostedharnessevent",
            index=models.Index(
                models.F("attempt"),
                KeyTextTransform("scenario_key", "payload"),
                models.F("live_seq"),
                condition=models.Q(live_seq__isnull=False),
                name="idx_hevent_attempt_scen_lseq",
            ),
        ),
        AddIndexConcurrently(
            model_name="hostedharnessevent",
            index=models.Index(
                fields=["created_at", "event_id"],
                condition=models.Q(event_type__in=("heartbeat", "scenario_turn")),
                name="idx_hevent_prunable_created",
            ),
        ),
    ]
