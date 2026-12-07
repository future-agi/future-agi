import json

from django.core.management.base import BaseCommand, CommandError

from model_hub.services.eval_version_alignment_pass import (
    format_alignment_report,
    run_alignment_pass,
)


class Command(BaseCommand):
    help = (
        "Align differing single user eval templates with their default version and "
        "fill empty snapshot/kept-from-row holes across live versions. "
        "Dry-run by default; pass --write to apply changes."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--write",
            action="store_true",
            default=False,
            help="Write aligned versions and hole fills to the database (default: dry run).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="Print the result dictionary as JSON instead of plain text.",
        )
        parser.add_argument(
            "--template-id",
            type=str,
            default=None,
            help="Optional EvalTemplate UUID to limit the pass to a single template.",
        )

    def handle(self, *args, **options):
        try:
            result = run_alignment_pass(
                write=options["write"],
                template_id=options["template_id"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        if options["as_json"]:
            self.stdout.write(json.dumps(result, indent=2))
        else:
            self.stdout.write(format_alignment_report(result))

        if result["errors"]["count"]:
            raise CommandError(
                f"Alignment pass failed on {result['errors']['count']} template(s); "
                "see errors in output."
            )
