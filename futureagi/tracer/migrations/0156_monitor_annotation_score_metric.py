"""The feedback score monitor metric (scores on one annotation label)."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0155_saved_view_trace_drawer"),
    ]

    operations = [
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
                    ("annotation_score", "Feedback score"),
                ],
                max_length=100,
            ),
        ),
    ]
