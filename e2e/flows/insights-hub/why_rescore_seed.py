"""Plant an eval's past for INSIGHTSHUB-E2E-025: when its versions were made,
and the results it gave on the seeded traces, each at its trace's hour.

The template, both versions and the eval config are made through the API by
the flow. Two things no API can write already aged, and the harness has no
clock control: a version's ``created_at`` (the eval lane dates a change by
it, tracer/services/why/collectors/eval.py _version_events), and an eval
result's ``created_at`` (the eval series and the re-score's sample read the
eval logger by it, why_events.py _scored_rows). So this script stamps the two
versions and writes one scored row per trace, as the eval runner writes a
trace's result (target ``trace``, anchored to the root span), with the field
set tracer/management/commands/_insights_demo_scenarios.py eval_results
uses, then dates each row as that file's ``stamp_rows`` does. It writes
nothing else: the explanation is started through the API and run by the
real Why workflow.
"""

import json
import os


def main():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
    import django

    django.setup()
    from django.db import connection, transaction

    from model_hub.models.evals_metric import EvalTemplateVersion
    from tracer.models.custom_eval_config import CustomEvalConfig
    from tracer.models.observation_span import EvalLogger, EvalTargetType

    config = CustomEvalConfig.objects.select_related("project").get(
        pk=os.environ["SEED_CONFIG_ID"],
        project_id=os.environ["SEED_PROJECT_ID"],
        project__organization_id=os.environ["SEED_ORG_ID"],
    )
    versions = json.loads(os.environ["SEED_VERSIONS"])
    rows = json.loads(os.environ["SEED_ROWS"])
    with transaction.atomic():
        for version in versions:
            stamped = EvalTemplateVersion.objects.filter(
                pk=version["id"], eval_template_id=config.eval_template_id
            ).update(created_at=version["at"], updated_at=version["at"])
            if stamped != 1:
                raise RuntimeError(f"version {version['id']} is not this eval's")
        written = EvalLogger.objects.bulk_create(
            [
                EvalLogger(
                    target_type=EvalTargetType.TRACE,
                    trace_id=row["trace_id"],
                    observation_span_id=row["span_id"],
                    custom_eval_config_id=config.pk,
                    eval_id=str(config.eval_template_id),
                    eval_type_id="CustomPromptEvaluator",
                    status="completed",
                    output_bool=bool(row["passed"]),
                    output_float=1.0 if row["passed"] else 0.0,
                    eval_explanation="pass" if row["passed"] else "fail",
                    results_explanation={
                        "reason": "pass" if row["passed"] else "fail"
                    },
                )
                for row in rows
            ]
        )
        table = connection.ops.quote_name(EvalLogger._meta.db_table)
        with connection.cursor() as cursor:
            for logged, row in zip(written, rows, strict=True):
                cursor.execute(
                    f"UPDATE {table} SET created_at = %s, updated_at = %s WHERE id = %s",  # noqa: S608 - table name from the model
                    [row["at"], row["at"], str(logged.pk)],
                )
    print(json.dumps({"rowIds": [str(logged.pk) for logged in written]}))


if __name__ == "__main__":
    main()
