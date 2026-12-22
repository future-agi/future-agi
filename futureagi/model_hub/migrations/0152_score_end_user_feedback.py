from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint"],
    "tables": ["postgres:model_hub_score"],
    "mitigation": (
        "Updates Score.score_source choices (metadata-only, no table rewrite) and "
        "replaces the two null-annotator partial unique constraints on "
        "model_hub_score (unique_score_trace_label_null_annotator and "
        "unique_score_span_label_null_annotator) to exclude end_user feedback rows "
        "(score_source != 'end_user'). The new predicate is strictly narrower than "
        "the previous partial index predicate, so no existing rows can violate it "
        "and no data backfill is performed. Because PostgreSQL rebuilds each "
        "partial unique index during RemoveConstraint + AddConstraint, it holds a "
        "brief lock while scanning live null-annotator rows; run under the update "
        "job's lock_timeout during a low-write window. Reversing drops and "
        "recreates the original predicates once no duplicate end_user rows exist."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0151_annotationexportjob"),
    ]

    operations = [
        migrations.AlterField(
            model_name="score",
            name="score_source",
            field=models.CharField(
                choices=[
                    ("human", "Human"),
                    ("api", "Api"),
                    ("auto", "Auto"),
                    ("imported", "Imported"),
                    ("end_user", "End User"),
                ],
                default="human",
                max_length=20,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="score",
            name="unique_score_trace_label_null_annotator",
        ),
        migrations.RemoveConstraint(
            model_name="score",
            name="unique_score_span_label_null_annotator",
        ),
        migrations.AddConstraint(
            model_name="score",
            constraint=models.UniqueConstraint(
                fields=("trace", "label"),
                condition=models.Q(
                    deleted=False, trace__isnull=False, annotator__isnull=True
                )
                & ~models.Q(score_source="end_user"),
                name="unique_score_trace_label_null_annotator",
            ),
        ),
        migrations.AddConstraint(
            model_name="score",
            constraint=models.UniqueConstraint(
                fields=("observation_span", "label"),
                condition=models.Q(
                    deleted=False,
                    observation_span__isnull=False,
                    annotator__isnull=True,
                )
                & ~models.Q(score_source="end_user"),
                name="unique_score_span_label_null_annotator",
            ),
        ),
    ]
