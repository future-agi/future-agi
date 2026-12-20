"""A socket marks a session support started for the user.

The assistant socket reads the mark when it builds the context its tools run
in, so a tool that creates API keys can turn that session away.
"""

import asyncio
from urllib.parse import quote

import pytest
from asgiref.testing import ApplicationCommunicator

from accounts.services.sos_service import start_sos_session
from accounts.services.token_service import issue_tokens
from tfc.middleware.jwt_auth import JWTAuthMiddleware

pytestmark = pytest.mark.django_db(transaction=True)


def _scope_seen_by_the_consumer(bearer):
    scopes = []

    async def inner(scope, receive, send):
        scopes.append(scope)
        await send({"type": "websocket.accept"})

    async def run():
        app = ApplicationCommunicator(
            JWTAuthMiddleware(inner),
            {
                "type": "websocket",
                "path": "/ws/connect/",
                "query_string": b"",
                "subprotocols": ["fi.auth.v1", f"bearer.{quote(bearer, safe='')}"],
            },
        )
        await app.send_input({"type": "websocket.connect"})
        await app.receive_output(timeout=5)
        await app.wait(timeout=5)

    asyncio.run(run())
    assert len(scopes) == 1
    return scopes[0]


def test_a_support_session_is_marked_on_the_socket(user):
    tokens = start_sos_session(user, source="test")
    scope = _scope_seen_by_the_consumer(tokens["access"])

    assert scope["support_session"] is True


def test_the_users_own_sign_in_is_not_marked_on_the_socket(user):
    scope = _scope_seen_by_the_consumer(issue_tokens(user)["access"])

    assert scope["support_session"] is False
