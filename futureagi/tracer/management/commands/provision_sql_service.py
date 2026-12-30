import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.sql_workbench.provision import service_access_ddl


class Command(BaseCommand):
    help = "Print least-privilege SQL worker DDL. Application-only; never give this account to BI clients."

    def add_arguments(self, parser):
        parser.add_argument("--principal", default="ro_sql_workbench")
        parser.add_argument("--client-cidr", default="127.0.0.1/32")
        parser.add_argument("--include-derived-metrics", action="store_true")
        parser.add_argument(
            "--estimate",
            action="store_true",
            help="Provision a separate advisory principal with one slot and a five-second ceiling.",
        )
        parser.add_argument(
            "--output",
            default="",
            help="Write the generated DDL to this file path (mode 0600) instead of stdout.",
        )

    def handle(self, *args, **options):
        try:
            statements = service_access_ddl(
                database=settings.TRAJECTDB.get("TRAJECTDB_DATABASE", "default"),
                principal=options["principal"],
                cidr=options["client_cidr"],
                eval_table="tracer_eval_logger_v2",
                include_derived_metrics=options["include_derived_metrics"],
                estimate=options["estimate"],
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        header = "-- Application service principal only. Never distribute to notebooks or BI clients."
        body = (
            "\n".join([header, *(statement + ";" for statement in statements)]) + "\n"
        )
        output_path = options.get("output") or ""
        if output_path:
            fd = os.open(output_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            return
        self.stdout.write(header)
        for statement in statements:
            self.stdout.write(statement + ";")
