"""Anomaly-detection monitors (k and history length) and the daily cost metric."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0149_observe_comment"),
    ]

    operations = [
        migrations.AddField(
            model_name="useralertmonitor",
            name="anomaly_std_multiplier",
            field=models.FloatField(
                default=3.0,
                db_default=3.0,
                help_text="Anomaly detection: how many standard deviations from the mean count as an anomaly.",
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="anomaly_history_periods",
            field=models.PositiveIntegerField(
                default=7,
                db_default=7,
                help_text="Anomaly detection: how many past evaluation periods form the baseline.",
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="last_evaluation_state",
            field=models.CharField(
                blank=True,
                default="",
                db_default="",
                max_length=32,
                help_text="Anomaly detection: what the last check found (normal, anomaly or insufficient_history); empty before the first check.",
            ),
        ),
        migrations.AddField(
            model_name="useralertmonitor",
            name="last_evaluation_at",
            field=models.DateTimeField(
                blank=True,
                null=True,
                help_text="Anomaly detection: when the last check ran.",
            ),
        ),
        migrations.AlterField(
            model_name="useralertmonitor",
            name="metric_type",
            field=models.CharField(
                choices=[
                    ("count_of_errors", "Count of errors"),
                    (
                        "error_rates_for_function_calling",
                        "Error rates for function calling",
                    ),
                    ("error_free_session_rates", "Error free session rates"),
                    ("service_provider_error_rates", "Service provider error rates"),
                    ("llm_api_failure_rates", "LLM API failure rates"),
                    ("span_response_time", "Span response time"),
                    ("llm_response_time", "LLM response time"),
                    ("token_usage", "Token usage"),
                    ("daily_tokens_spent", "Daily tokens spent"),
                    ("monthly_tokens_spent", "Monthly tokens spent"),
                    ("daily_cost", "Daily cost (USD)"),
                    ("evaluation_metrics", "Evaluation metrics"),
                ],
                max_length=100,
            ),
        ),
        migrations.AlterField(
            model_name="useralertmonitor",
            name="threshold_type",
            field=models.CharField(
                choices=[
                    ("static", "Static"),
                    ("percentage_change", "Percentage Change"),
                    ("anomaly_detection", "Anomaly Detection"),
                ],
                default="percentage_change",
                help_text="Method to set the threshold for the monitor (Static, Percentage change or Anomaly detection).",
                max_length=50,
            ),
        ),
    ]
