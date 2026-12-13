"""Regression tests for one-time WebSocket ticket redemption in JWTAuthMiddleware."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from django.utils import timezone

from accounts.models import Organization, User
from accounts.models.auth_token import SOS_ORIGIN, AuthToken, AuthTokenType
from accounts.services.handoff_exchange import KIND_WS, issue
from tfc.middleware.jwt_auth import INVALID_TOKEN_CLOSE_CODE, JWTAuthMiddleware


@pytest.mark.django_db(transaction=True)
class TestJWTAuthMiddlewareTicketRedemption:
    def _make_user_and_token(self, email: str, *, is_active: bool = True, auth_origin: str = ""):
        org = Organization.objects.create(name=f"Org-{uuid.uuid4().hex[:8]}")
        user = User.objects.create_user(
            email=email,
            password="Str0ng!Password#2026",
            name="WS User",
            organization=org,
        )
        token = AuthToken.objects.create(
            user=user,
            auth_type=AuthTokenType.ACCESS.value,
            is_active=is_active,
            last_used_at=timezone.now(),
            auth_origin=auth_origin,
        )
        return user, token

    def _run_middleware(self, path: str, query_string: bytes):
        captured_scope = {}
        sent = []

        async def inner(scope, receive, send):
            captured_scope.update(scope)
            await send({"type": "websocket.accept"})

        async def receive():
            return {"type": "websocket.connect"}

        async def send(msg):
            sent.append(msg)

        middleware = JWTAuthMiddleware(inner)
        scope = {
            "type": "websocket",
            "path": path,
            "root_path": "",
            "query_string": query_string,
            "subprotocols": [],
            "headers": [],
        }
        asyncio.run(middleware(scope, receive, send))
        return captured_scope, sent

    def test_valid_ws_ticket_authenticates_restores_query_and_blocks_replay(self):
        user, token = self._make_user_and_token("ws-ticket-ok@acme.example")
        ticket = issue(
            KIND_WS,
            {
                "user_id": str(user.id),
                "session_id": str(token.id),
                "path": "/ws/connect/",
                "query": {"organization_id": str(user.organization_id)},
            },
        )

        scope, sent = self._run_middleware(
            "/ws/connect/", f"ticket={ticket}".encode()
        )
        assert scope["user"].id == user.id
        assert str(scope["auth_token_id"]) == str(token.id)
        assert scope["support_session"] is False
        assert scope["query_string"] == f"organization_id={user.organization_id}".encode()
        assert sent == [{"type": "websocket.accept"}]

        # Replaying the same single-use ticket must close with 4003.
        scope2, sent2 = self._run_middleware(
            "/ws/connect/", f"ticket={ticket}".encode()
        )
        assert "user" not in scope2
        assert any(
            m.get("type") == "websocket.close"
            and m.get("code") == INVALID_TOKEN_CLOSE_CODE
            for m in sent2
        )

    def test_ws_ticket_for_different_path_is_refused(self):
        user, token = self._make_user_and_token("ws-ticket-path@acme.example")
        ticket = issue(
            KIND_WS,
            {
                "user_id": str(user.id),
                "session_id": str(token.id),
                "path": "/ws/connect/",
                "query": {},
            },
        )

        scope, sent = self._run_middleware(
            "/ws/falcon-ai/", f"ticket={ticket}".encode()
        )
        assert "user" not in scope
        assert any(
            m.get("type") == "websocket.close"
            and m.get("code") == INVALID_TOKEN_CLOSE_CODE
            for m in sent
        )

    def test_ws_ticket_refuses_revoked_session_and_marks_sos_sessions(self):
        user, revoked = self._make_user_and_token(
            "ws-ticket-revoked@acme.example", is_active=False
        )
        ticket = issue(
            KIND_WS,
            {
                "user_id": str(user.id),
                "session_id": str(revoked.id),
                "path": "/ws/connect/",
                "query": {},
            },
        )
        scope, sent = self._run_middleware(
            "/ws/connect/", f"ticket={ticket}".encode()
        )
        assert "user" not in scope
        assert any(
            m.get("type") == "websocket.close"
            and m.get("code") == INVALID_TOKEN_CLOSE_CODE
            for m in sent
        )

        sos_user, sos_token = self._make_user_and_token(
            "ws-ticket-sos@acme.example", auth_origin=SOS_ORIGIN
        )
        sos_ticket = issue(
            KIND_WS,
            {
                "user_id": str(sos_user.id),
                "session_id": str(sos_token.id),
                "path": "/ws/connect/",
                "query": {},
            },
        )
        sos_scope, sos_sent = self._run_middleware(
            "/ws/connect/", f"ticket={sos_ticket}".encode()
        )
        assert sos_scope["user"].id == sos_user.id
        assert sos_scope["support_session"] is True
        assert sos_sent == [{"type": "websocket.accept"}]
