"""Forget the client a vendor's authorization server registered for us.

When a vendor takes no client metadata document, the first sign-in there
registers a client for us, and every later sign-in reuses it. Run this
command when the vendor has revoked or rotated that client: it deletes the
one client stored for exactly the issuer and redirect URI given, and the next
sign-in at that vendor registers a new client. It prints the deleted row's id
and the count, never the client id, and changes nothing when no client
matches. It also says how many connected accounts signed in with that client and
what becomes of them: every organization shares it, and without its secret their
tokens cannot be renewed.

Every organization's own app's client (end users' sign-ins) shares one
redirect URI, the hosted callback, so those are told apart by
``--organization``: with it, the command forgets that organization's app's
client; without it, Future AGI's shared client. A vendor that does not name
itself in its answers sends people back to an address of its own; when only
that one has a client, the command says which it is.
"""

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.mcp_upstream_oauth import AgentccMCPUpstreamClient
from agentcc.services.mcp_upstream_oauth import own_address


class Command(BaseCommand):
    help = (
        "Forget the client a vendor registered for us, after the vendor revoked "
        "or rotated it. Deletes only the client stored for exactly this issuer "
        "and redirect URI (and organization, for an app's own client); the next "
        "sign-in at that vendor registers a new one."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--issuer", required=True, help="The vendor's issuer, exactly as stored."
        )
        parser.add_argument(
            "--redirect", required=True, help="Our redirect URI, exactly as stored."
        )
        parser.add_argument(
            "--organization",
            default=None,
            help="The organization id whose own app's client to forget; "
            "without it, Future AGI's shared client.",
        )

    def handle(self, *args, **options):
        issuer, redirect = options["issuer"], options["redirect"]
        for name, value in (("--issuer", issuer), ("--redirect", redirect)):
            if not (value or "").strip():
                raise CommandError(f"{name} is required and must not be blank")
        organization = options.get("organization")
        if organization is not None and not organization.strip():
            raise CommandError("--organization must not be blank when given")
        where = f"issuer {issuer} redirect {redirect}"
        if organization is not None:
            where += f" organization {organization}"
        owner = (
            {"app_organization__isnull": True}
            if organization is None
            else {"app_organization_id": organization}
        )
        matching = AgentccMCPUpstreamClient.objects.filter(
            issuer=issuer, redirect_uri=redirect
        )
        with transaction.atomic():
            try:
                row = matching.filter(**owner).first()
            except (ValueError, ValidationError) as exc:
                raise CommandError(
                    f"--organization is not an id: {organization}"
                ) from exc
            if row is None:
                apps = (
                    matching.filter(app_organization__isnull=False).count()
                    if organization is None
                    else 0
                )
                hint = (
                    f" ({apps} app clients stored there; name one with --organization)"
                    if apps
                    else ""
                )
                own = own_address(redirect, issuer)
                if AgentccMCPUpstreamClient.objects.filter(
                    issuer=issuer, redirect_uri=own, **owner
                ).exists():
                    hint = f" (its client is stored with redirect {own})"
                self.stdout.write(
                    f"no registered client for {where}; nothing deleted{hint}"
                )
                return
            pk = row.pk
            accounts = _accounts_of(row)
            deleted, _ = row.delete()
        self.stdout.write(f"forgot client row {pk} for {where}; deleted {deleted}")
        if accounts:
            self.stdout.write(accounts)


def _accounts_of(row: AgentccMCPUpstreamClient) -> str:
    """What forgetting ``row`` means for the accounts signed in with it, or ""."""
    found = AgentccMCPCredential.objects.filter(
        kind=AgentccMCPCredential.Kind.OAUTH,
        status=AgentccMCPCredential.Status.ACTIVE,
        oauth_issuer=row.issuer,
        oauth_client_id=row.client_id,
    )
    if row.app_organization_id:
        found = found.filter(organization_id=row.app_organization_id)
    count = found.count()
    if not count:
        return ""
    organizations = found.order_by().values("organization_id").distinct().count()
    who = (
        f"{count} connected account{'' if count == 1 else 's'} in {organizations} "
        f"organization{'' if organizations == 1 else 's'} signed in with it"
    )
    if row.encrypted_secret:
        return (
            f"{who}: its secret is gone, so when their present tokens end, these "
            "people have to sign in again"
        )
    return f"{who}: they go on only while the vendor still knows that client"
