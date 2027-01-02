# The Topics alert kinds (0157_topics_buildout) and dev's feedback score
# (0155_platform_observe_parity) each set metric_type's choices without the
# other's, so the merged state needs the full list. Choices only: no database
# change.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0162_why_explanation_saved"),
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
                    ("derived_metric", "Derived metric"),
                    ("annotation_score", "Feedback score"),
                    ("topic_measure", "Topic measure"),
                    ("topic_volume", "Topic volume"),
                    ("topic_new", "New topic"),
                ],
                max_length=100,
            ),
        ),
    ]
