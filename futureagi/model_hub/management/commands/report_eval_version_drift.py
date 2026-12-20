import json

from django.core.management.base import BaseCommand

from model_hub.services.eval_version_drift_report import build_report, format_report


class Command(BaseCommand):
    help = "Print a read-only report of drift between EvalTemplate rows and versions."

    def add_arguments(self, parser):
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Print the report dictionary as JSON instead of plain text.",
        )

    def handle(self, *args, **options):
        report = build_report()
        if options["as_json"]:
            self.stdout.write(json.dumps(report, indent=2))
        else:
            self.stdout.write(format_report(report))
