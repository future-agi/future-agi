"""EE's r2.1b settled-entry stream routes (FA-8a), under
``/agentcc/managed-credits/settled-entries/``.

EE's service credential (``X-Api-Key`` and ``X-Secret-Key``, the same pair
the provisioning API takes) calls three POST routes for its WalletSubject:

- ``settled-entries/``: ``{"subject", "cursor"}`` answers one pinned page;
- ``settled-entries/ack/``: ``{"subject", "cursor", "pageId"}`` ACKs it;
- ``settled-entries/recover/``: ``{"subject", "recoveryId", "reason"}``
  starts or replays an explicit full archival replay.

Every answer is a SettledEntriesAnswerR21b: ``{"kind": "ok", "value": ...}``
with status 200, or ``{"kind": "refused", "refusal": {"code", "httpStatus",
...}}`` with the refusal's own status. A missing, wrong or retired credential
is the same ``subject_mismatch`` as a subject that is not the caller's.
Bodies are decoded strictly: an unknown or missing field is
``settled_entries_request_invalid``. The rules themselves live in
``agentcc.services.settled_entries``.
"""

import json
from contextvars import ContextVar
from importlib import import_module as _import_module
from typing import Any

import structlog
from django.db import DatabaseError, connections
from django.http import HttpResponse
from rest_framework import serializers
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from agentcc.services import settled_entries as stream
from agentcc.services.ee_provisioning_availability import provisioning_enabled
from tfc.utils.api_contracts import validated_request

provisioning: Any
try:
    provisioning = _import_module("agentcc.services.mcp_service_provisioning")
except ImportError:
    provisioning = None

logger = structlog.get_logger(__name__)

TAG = "agentcc-settled-entries"


class SettledEntriesSubjectSerializer(serializers.Serializer):
    orgId = serializers.CharField()
    faOrgId = serializers.CharField()


class SettledEntriesListRequestSerializer(serializers.Serializer):
    subject = SettledEntriesSubjectSerializer()
    cursor = serializers.CharField(
        allow_null=True, allow_blank=True, trim_whitespace=False
    )


class SettledEntriesAckRequestSerializer(serializers.Serializer):
    subject = SettledEntriesSubjectSerializer()
    cursor = serializers.CharField(allow_blank=True, trim_whitespace=False)
    pageId = serializers.CharField()


class SettledEntriesRecoverReasonSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["cursor_expired", "checkpoint_lost"])
    cursor = serializers.CharField(
        required=False, allow_blank=True, trim_whitespace=False
    )


class SettledEntriesRecoverRequestSerializer(serializers.Serializer):
    subject = SettledEntriesSubjectSerializer()
    recoveryId = serializers.CharField()
    reason = SettledEntriesRecoverReasonSerializer()


class SettledEntriesAnswerSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["ok", "refused"])
    value = serializers.DictField(required=False)
    refusal = serializers.DictField(required=False)


def _answer(payload: str) -> HttpResponse:
    # The value is the committed bytes, so a replay answers them unchanged.
    return HttpResponse(
        '{"kind":"ok","value":' + payload + "}",
        status=200,
        content_type="application/json",
    )


def _refused(refusal: stream.Refusal) -> HttpResponse:
    body = {"kind": "refused", "refusal": refusal.body()}
    return HttpResponse(
        json.dumps(body, separators=(",", ":")),
        status=refusal.status,
        content_type="application/json",
    )


class _LenientJSONParser(JSONParser):
    """Malformed JSON is the stream's own request_invalid, not DRF's 400."""

    def parse(self, stream_, media_type=None, parser_context=None):
        try:
            return super().parse(stream_, media_type, parser_context)
        except ParseError:
            return {"__malformed__": True}


# The credential's verdict for the request being served. A body that fails
# validation is answered only after the caller is authenticated: an
# unauthenticated caller gets subject_mismatch whatever it sent.
_CREDENTIAL_REFUSAL: ContextVar = ContextVar("settled_entries_refusal", default=None)


def _invalid_request(errors) -> HttpResponse:
    return _refused(_CREDENTIAL_REFUSAL.get() or stream.request_invalid())


def _exact(value, required: set, optional: frozenset = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise stream.request_invalid()
    keys = set(value)
    if not required <= keys or not keys <= required | optional:
        raise stream.request_invalid()
    return value


def _subject(value) -> dict:
    subject = _exact(value, {"orgId", "faOrgId"})
    if not all(stream.is_identifier(subject[key]) for key in ("orgId", "faOrgId")):
        raise stream.request_invalid()
    return subject


def _token(value) -> str:
    if not isinstance(value, str):
        raise stream.request_invalid()
    if not stream.is_cursor(value):
        raise stream.Refusal("cursor_invalid", 400)
    return value


def _reason(value) -> dict:
    if not isinstance(value, dict):
        raise stream.request_invalid()
    if value.get("kind") == "checkpoint_lost":
        return _exact(value, {"kind"})
    if value.get("kind") == "cursor_expired":
        reason = _exact(value, {"kind", "cursor"})
        _token(reason["cursor"])
        return reason
    raise stream.request_invalid()


class _SettledEntriesView(APIView):
    """EE's service credential is checked here, not by DRF, so that every
    refusal (including a missing credential) is the stream's own answer."""

    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [_LenientJSONParser]
    fields: set = set()

    @classmethod
    def as_view(cls, **initkwargs):
        # Each publication batch must be a real transaction, never a savepoint
        # of a request-wide one: opt out of ATOMIC_REQUESTS on every database.
        view = super().as_view(**initkwargs)
        view._non_atomic_requests = set(connections)  # type: ignore[attr-defined]
        return view

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # Runs before the decorated handler decodes the body.
        request._stream_organization = None
        try:
            request._stream_organization = self._authenticate(request)
            refusal = None
        except stream.Refusal as refused:
            refusal = refused
        except (DatabaseError, stream.LedgerUnavailable):
            # The credential lookup is a store read: an outage is unavailable.
            logger.warning("settled_entries_unavailable", route=self.__class__.__name__)
            refusal = stream.unavailable("no")
        request._stream_refusal = refusal
        _CREDENTIAL_REFUSAL.set(refusal)

    def _organization(self, request):
        refusal = getattr(request, "_stream_refusal", None)
        if refusal is not None:
            raise refusal
        if getattr(request, "_stream_organization", None) is not None:
            return request._stream_organization
        return self._authenticate(request)

    def _authenticate(self, request):
        if not provisioning_enabled() or provisioning is None:
            # The provisioning kill switch or uninstalled service is an outage, not a mismatch.
            raise stream.unavailable("no")
        api_key = request.headers.get("X-Api-Key") or ""
        secret = request.headers.get("X-Secret-Key") or ""
        if request.headers.get("Authorization") or not api_key or not secret:
            raise stream.subject_mismatch()
        credential = provisioning.authenticate(api_key, secret)
        if credential is None:
            raise stream.subject_mismatch()
        return credential.organization

    def _body(self, request) -> dict:
        # The JSON parser keeps raw types; nothing here coerces them.
        body = request.data
        if type(body) is not dict:
            raise stream.request_invalid()
        body = dict(body)
        body = _exact(body, self.fields)
        body["subject"] = _subject(body["subject"])
        return body

    def post(self, request):
        try:
            organization = self._organization(request)
            body = self._body(request)
            return _answer(self.serve(organization, body))
        except stream.Refusal as refusal:
            return _refused(refusal)
        except (DatabaseError, stream.LedgerUnavailable):
            # An outage is never absence; nothing was committed.
            logger.warning("settled_entries_unavailable", route=self.__class__.__name__)
            return _refused(stream.unavailable("no"))

    def serve(self, organization, body) -> str:
        raise NotImplementedError


class SettledEntriesListView(_SettledEntriesView):
    """POST managed-credits/settled-entries/: one pinned page."""

    fields = {"subject", "cursor"}

    @validated_request(
        SettledEntriesListRequestSerializer,
        responses={200: SettledEntriesAnswerSerializer},
        reject_unknown_fields=True,
        validation_error_response=_invalid_request,
        tags=[TAG],
    )
    def post(self, request):
        return super().post(request)

    def serve(self, organization, body):
        cursor = body["cursor"]
        if cursor is not None:
            cursor = _token(cursor)
        return stream.list_entries(organization, body["subject"], cursor)


class SettledEntriesAckView(_SettledEntriesView):
    """POST managed-credits/settled-entries/ack/: ACK one whole page."""

    fields = {"subject", "cursor", "pageId"}

    @validated_request(
        SettledEntriesAckRequestSerializer,
        responses={200: SettledEntriesAnswerSerializer},
        reject_unknown_fields=True,
        validation_error_response=_invalid_request,
        tags=[TAG],
    )
    def post(self, request):
        return super().post(request)

    def serve(self, organization, body):
        cursor = _token(body["cursor"])
        if not stream.is_identifier(body["pageId"]):
            raise stream.request_invalid()
        return stream.ack(organization, body["subject"], cursor, body["pageId"])


class SettledEntriesRecoverView(_SettledEntriesView):
    """POST managed-credits/settled-entries/recover/: explicit full replay."""

    fields = {"subject", "recoveryId", "reason"}

    @validated_request(
        SettledEntriesRecoverRequestSerializer,
        responses={200: SettledEntriesAnswerSerializer},
        reject_unknown_fields=True,
        validation_error_response=_invalid_request,
        tags=[TAG],
    )
    def post(self, request):
        return super().post(request)

    def serve(self, organization, body):
        if not stream.is_identifier(body["recoveryId"]):
            raise stream.request_invalid()
        reason = _reason(body["reason"])
        return stream.recover(organization, body["subject"], body["recoveryId"], reason)
