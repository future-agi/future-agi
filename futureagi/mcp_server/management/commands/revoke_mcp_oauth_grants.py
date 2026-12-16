"""Revoke MCP OAuth grants (DB connections and cache tokens) for a user or organization."""

from django.core.management.base import BaseCommand, CommandError

from mcp_server.oauth_revocation import revoke_mcp_oauth_grants


class Command(BaseCommand):
    help = (
        "Revoke all MCP OAuth refresh and access grants for a user and/or organization."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--user-id",
            dest="user_id",
            default=None,
            help="UUID of the user whose MCP OAuth grants should be revoked.",
        )
        parser.add_argument(
            "--organization-id",
            dest="organization_id",
            default=None,
            help="UUID of the organization whose MCP OAuth grants should be revoked.",
        )

    def handle(self, *args, **options):
        user_id = options["user_id"]
        organization_id = options["organization_id"]
        if not user_id and not organization_id:
            raise CommandError(
                "Specify at least one of --user-id or --organization-id."
            )

        summary = revoke_mcp_oauth_grants(
            user_id=user_id,
            organization_id=organization_id,
        )
        self.stdout.write(
            self.style.SUCCESS(
                "Revoked MCP OAuth grants: "
                f"connections={summary['connections_revoked']}, "
                f"cache_grants={summary['cache_grants_revoked']}"
            )
        )
