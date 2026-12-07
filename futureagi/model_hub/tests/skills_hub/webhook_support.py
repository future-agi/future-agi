"""Synthetic webhook fixtures shared by the Skills webhook tests. No network."""

import socket

from model_hub.models.skills_hub_webhooks import HubSkillWebhookEndpoint
from model_hub.services.skills_hub.events.endpoints import url_display, url_redacted
from model_hub.services.skills_hub.events.outbox import LABEL_MOVED
from model_hub.services.skills_hub.events.signing import encrypt_secret, encrypt_url
from model_hub.services.skills_hub.v11.types import SkillPrincipal, SkillScope

PUBLIC_ADDRESS = "93.184.216.34"
SECRET = "whsec_synthetic-signing-secret-for-tests"


def address_info(*addresses):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            6,
            "",
            (address, 0),
        )
        for address in addresses
    ]


def make_endpoint(
    *,
    workspace,
    url="https://receiver.invalid/hook",
    enabled=True,
    event_types=(LABEL_MOVED,),
    secret=SECRET,
):
    return HubSkillWebhookEndpoint.objects.create(
        organization_id=workspace.organization_id,
        workspace=workspace,
        url_ciphertext=encrypt_url(url),
        url_display=url_display(url),
        url_redacted=url_redacted(url),
        event_types=list(event_types),
        secret_ciphertext=encrypt_secret(secret),
        secret_hint=secret[-4:],
        enabled=enabled,
    )


def principal_for(user, workspace, *, kind="human", api_key_id=None):
    return SkillPrincipal(
        SkillScope(workspace.organization_id, workspace.pk),
        user.pk,
        api_key_id,
        kind,
    )
