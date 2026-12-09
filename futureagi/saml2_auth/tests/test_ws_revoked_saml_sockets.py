"""Open SAML sockets close once the SAML credentials they were opened with end.

Sockets go through the production JWT middleware and URL router, as in
sockets/tests/test_membership_revalidation.py, and SAML credentials end
through the real IdP configuration views or the management command. Each user
whose SAML credential ends is sent a notice, so the socket opened with it
closes with 4001 before another push reaches it. The same user's ordinary
sign-in, and the socket opened with it, stay open.
"""

import asyncio
from io import StringIO
from uuid import uuid4

import pytest
from asgiref.sync import sync_to_async
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command

from saml2_auth.tests.test_config import _as_org_owner
from sockets.tests.test_membership_revalidation import (  # noqa: F401 - fixture
    SIGN_IN_ENDED_CLOSE_CODE,
    broadcast,
    closed,
    disconnect,
    frames,
    open_socket,
    outputs,
    process_channel_layer,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.integration]


def end_saml_sign_ins(event, owner, idp):
    """Run one event that ends the SAML credentials issued through ``idp``."""

    if event == "revoke-command":
        call_command("revoke_saml_tokens", stdout=StringIO())
        return
    client = _as_org_owner(owner)
    if event == "idp-edit":
        response = client.put(
            f"/saml2_auth/idp-uploads/{idp.id}/",
            {
                "name": "renamed-idp",
                "identity_type": str(idp.identity_type),
                "is_enabled": "true",
                "file": SimpleUploadedFile(
                    "idp.xml", idp.meta.encode(), content_type="application/xml"
                ),
            },
            format="multipart",
        )
    elif event == "idp-removal":
        response = client.delete(f"/saml2_auth/idp-uploads/{idp.id}/")
    else:
        raise AssertionError(f"unknown event {event}")
    assert response.status_code == 200, response.content


@pytest.mark.parametrize("event", ["idp-edit", "idp-removal", "revoke-command"])
def test_ending_saml_sign_ins_closes_their_open_sockets(
    event,
    saml_tenants,
    idp_a,
    make_saml_token,
):
    org, member = saml_tenants.org_a, saml_tenants.a2
    _row, saml_token = make_saml_token(member, org, idp_a)

    async def run():
        socket = await open_socket(member, org, token=saml_token)
        # None of these events ends the member's ordinary sign-in.
        ordinary = await open_socket(member, org)
        try:
            await sync_to_async(end_saml_sign_ins)(event, saml_tenants.a1, idp_a)
            message = {"marker": uuid4().hex}
            await broadcast(org, message)
            events = await outputs(socket)
            assert (frames(events), closed(events)) == ([], [SIGN_IN_ENDED_CLOSE_CODE])
            assert await ordinary.receive_json_from(timeout=10) == message
        finally:
            await disconnect(socket, ordinary)

    asyncio.run(run())
