"""Provision additive cluster objects; existing installs use a new database."""

from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import get_v2_config
from tracer.services.clickhouse.v2.cluster_schema import (
    ClusterTopology,
    native_plan,
)


class Command(BaseCommand):
    help = "Plan/apply versioned sharded ClickHouse schema (never converts existing tables)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Execute the additive plan; default prints SQL",
        )

    def handle(self, *args, **options):
        import clickhouse_connect

        from tracer.services.clickhouse.v2.cluster_apply import (
            apply_plan,
            executed_sql,
            http_session_factory,
        )
        from tracer.services.clickhouse.v2.cluster_cdc import verify_columns
        from tracer.services.clickhouse.v2.cluster_commands import (
            application_principals,
        )
        from tracer.services.clickhouse.v2.cluster_schema import dictionary_collection

        cfg = get_v2_config()
        try:
            topology = ClusterTopology.from_env(cfg["database"])
            steps = native_plan(topology)
            collection = dictionary_collection()
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        if not options["apply"]:
            # The executed form: dictionaries name the node-local credential
            # collection; the checksum covers the packaged step.
            for step in steps:
                self.stdout.write(
                    f"-- {step.key} {step.checksum}\n{executed_sql(step, collection)};"
                )
            return
        from model_hub.apps import explicit_management_mutation_authorized

        if not explicit_management_mutation_authorized(
            ["manage.py", "ch25_cluster_schema"]
        ):
            raise CommandError(
                "cluster schema apply requires an authorized bootstrap/operator process"
            )
        client = clickhouse_connect.get_client(
            host=cfg["host"],
            port=cfg["http_port"],
            username=cfg["user"],
            password=cfg["password"],
            database="default",
            send_receive_timeout=180,
        )
        try:
            verify_columns(client, topology, steps, allow_missing_additions=True)
            # Validate the logins the application actually writes/reads with,
            # not only this administrative session.
            count = apply_plan(
                client,
                topology,
                steps,
                principals=application_principals(),
                connect=http_session_factory(cfg["host"], cfg["http_port"]),
            )
            verify_columns(client, topology, steps)
        except Exception as exc:  # noqa: BLE001 - redact any driver failure
            # Driver failures may echo connection details. Do not print them.
            raise CommandError(
                f"cluster apply failed ({type(exc).__name__}); inspect DDL queue and retry the same plan"
            ) from None
        finally:
            client.close()
        self.stdout.write(f"Cluster schema verified; {count} new steps applied.")
