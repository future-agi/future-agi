"""Join the change explainer and Ask migrations with the error feed alert
email and investigation finding migrations that landed in parallel."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0152_traceinvestigationfinding_omega_rca"),
        ("tracer", "0154_merge_why_explainer_and_ask_version_split"),
    ]

    operations = []
