"""Authentication identities used by internal simulation services, and the calls a
coding agent's API key may make."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import TYPE_CHECKING, NamedTuple
from uuid import UUID

from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import (
    APIException,
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
)

from accounts.authentication import NO_WORKSPACE_ACCESS, APIKeyAuthentication

if TYPE_CHECKING:
    from accounts.models import OrgApiKey
    from simulate.models import HostedHarnessJob


class InternalServiceUser:
    """Minimal DRF identity for a caller holding ``INTERNAL_API_SECRET``."""

    is_authenticated = True
    is_internal_service = True


class InternalServiceAuthentication(BaseAuthentication):
    """Authenticate a trusted service without binding it to a tenant."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None

        from tfc.utils.internal_secret import matches_internal_api_secret

        if not matches_internal_api_secret(parts[1]):
            return None
        # Authentication has already consumed the bearer credential. Do not
        # retain the fleet-wide secret on request.auth for downstream code or
        # exception/logging integrations to accidentally expose.
        return InternalServiceUser(), None


EXECUTION_SUBMIT_TOKEN_PREFIX = "alkexec1."
DEFAULT_EXECUTION_SUBMIT_TOKEN_TTL_SECONDS = 24 * 3600
_EXECUTION_SUBMIT_SIGNING_CONTEXT = b"futureagi.simulate.execution_submit.v1"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes | None:
    if not encoded or not isinstance(encoded, str):
        return None
    padding = "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(
            encoded.encode("ascii") + padding.encode("ascii")
        )
    except (ValueError, UnicodeEncodeError):
        return None


def _execution_submit_signing_key(secret: str) -> bytes:
    return hmac.new(
        secret.encode("utf-8"),
        _EXECUTION_SUBMIT_SIGNING_CONTEXT,
        hashlib.sha256,
    ).digest()


def _configured_signing_secrets(secret: str | None = None) -> list[str]:
    if secret is not None:
        return [secret] if isinstance(secret, str) and secret else []
    from django.conf import settings

    secrets_list: list[str] = []
    for attr in ("INTERNAL_API_SECRET", "INTERNAL_API_SECRET_PREVIOUS"):
        val = getattr(settings, attr, "")
        if isinstance(val, str) and val:
            secrets_list.append(val)
    return secrets_list


def mint_execution_submit_token(
    test_execution_id: object,
    organization_id: object,
    *,
    secret: str | None = None,
    ttl_seconds: int = DEFAULT_EXECUTION_SUBMIT_TOKEN_TTL_SECONDS,
    now: float | None = None,
) -> str:
    """Mint a time-bounded HMAC token scoped to one execution and organization."""
    exec_uuid = UUID(str(test_execution_id))
    org_uuid = UUID(str(organization_id))
    signing_secrets = _configured_signing_secrets(secret)
    if not signing_secrets:
        raise ValueError("Internal signing secret is not configured")
    issued_at = time.time() if now is None else float(now)
    payload = {
        "eid": str(exec_uuid),
        "oid": str(org_uuid),
        "exp": int(issued_at + max(1, int(ttl_seconds))),
    }
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(
        _execution_submit_signing_key(signing_secrets[0]),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{EXECUTION_SUBMIT_TOKEN_PREFIX}{payload_b64}.{_b64url_encode(sig)}"


def verify_execution_submit_token(
    token: str,
    *,
    secret: str | None = None,
    now: float | None = None,
) -> tuple[UUID, UUID] | None:
    """Verify a scoped execution submit token and return ``(execution_id, org_id)``."""
    if not isinstance(token, str) or not token.startswith(
        EXECUTION_SUBMIT_TOKEN_PREFIX
    ):
        return None
    body = token[len(EXECUTION_SUBMIT_TOKEN_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    supplied_sig = _b64url_decode(sig_b64)
    if supplied_sig is None:
        return None
    signing_secrets = _configured_signing_secrets(secret)
    if not signing_secrets:
        return None
    matched = False
    for candidate_secret in signing_secrets:
        expected_sig = hmac.new(
            _execution_submit_signing_key(candidate_secret),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if secrets.compare_digest(supplied_sig, expected_sig):
            matched = True
            break
    if not matched:
        return None
    raw_payload = _b64url_decode(payload_b64)
    if raw_payload is None:
        return None
    try:
        payload = json.loads(raw_payload.decode("utf-8"))
        if not isinstance(payload, dict):
            return None
        exp = int(payload["exp"])
        current_time = time.time() if now is None else float(now)
        if exp <= current_time:
            return None
        return UUID(str(payload["eid"])), UUID(str(payload["oid"]))
    except (KeyError, TypeError, ValueError, UnicodeDecodeError):
        return None


class ExecutionSubmitUser:
    """DRF identity for a hosted runner bound to one execution and organization."""

    is_authenticated = True
    is_internal_service = True

    def __init__(self, test_execution_id: UUID, organization_id: UUID) -> None:
        self.scoped_test_execution_id = test_execution_id
        self.scoped_organization_id = organization_id


class ExecutionSubmitTokenAuthentication(BaseAuthentication):
    """Authenticate a bearer token scoped to one test execution and organization."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            return None
        try:
            raw_token = parts[1].decode("utf-8")
        except UnicodeDecodeError:
            return None
        if not raw_token.startswith(EXECUTION_SUBMIT_TOKEN_PREFIX):
            return None
        verified = verify_execution_submit_token(raw_token)
        if verified is None:
            raise AuthenticationFailed("Invalid or expired execution submit token")
        execution_id, organization_id = verified
        return ExecutionSubmitUser(execution_id, organization_id), None


class HarnessAttemptUser:
    is_authenticated = True
    is_harness_attempt = True

    def __init__(self, attempt) -> None:
        self.attempt = attempt
        self.organization = attempt.job.organization


def _bind_runner_request_scope(request, *, organization, workspace):
    """Bind request scope for internal runner callbacks without org API throttling."""
    request.organization = organization
    request.workspace = workspace
    setattr(request, NO_WORKSPACE_ACCESS, False)
    http_request = getattr(request, "_request", request)
    http_request._authenticated_request_scope = (organization, workspace)
    setattr(http_request, NO_WORKSPACE_ACCESS, False)


class HarnessAttemptAuthentication(BaseAuthentication):
    """Authenticate a bearer and fence against one registered hosted attempt."""

    def authenticate(self, request):
        from django.utils import timezone

        from simulate.models import HostedHarnessAttempt
        from simulate.services.hosted_harness import (
            HostedHarnessError,
            attempt_displaced,
            hash_secret,
        )

        resolver_match = getattr(request, "resolver_match", None)
        kwargs = getattr(resolver_match, "kwargs", {}) if resolver_match else {}
        attempt_id = kwargs.get("pk") or kwargs.get("attempt_id")
        if not attempt_id:
            raise HostedHarnessError(
                "attempt_mismatch",
                "attempt id is missing from the request path",
                status_code=403,
            )
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            raise HostedHarnessError(
                "authentication_required",
                "a harness attempt bearer is required",
                status_code=401,
            )
        try:
            supplied_token = parts[1].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HostedHarnessError(
                "authentication_invalid",
                "attempt bearer is not valid UTF-8",
                status_code=401,
            ) from exc
        fence = request.headers.get("X-Harness-Fence", "")
        try:
            attempt = (
                HostedHarnessAttempt.no_workspace_objects.using("default")
                .select_related("job", "job__organization")
                .get(id=attempt_id)
            )
        except (ValidationError, ValueError, HostedHarnessAttempt.DoesNotExist) as exc:
            raise HostedHarnessError(
                "attempt_not_found",
                "attempt was not found",
                status_code=404,
            ) from exc
        if not secrets.compare_digest(attempt.token_hash, hash_secret(supplied_token)):
            raise HostedHarnessError(
                "authentication_invalid",
                "attempt bearer is invalid",
                status_code=401,
            )
        if not fence or not secrets.compare_digest(
            attempt.fence_hash, hash_secret(fence)
        ):
            raise HostedHarnessError(
                "attempt_fenced",
                "attempt fence is invalid",
                status_code=403,
            )
        if timezone.now() >= attempt.expires_at:
            raise HostedHarnessError(
                "attempt_expired",
                "attempt bearer has expired",
                status_code=401,
            )
        if attempt_displaced(attempt, attempt.job):
            raise HostedHarnessError(
                "attempt_superseded",
                "attempt has been superseded",
                status_code=409,
            )
        _bind_runner_request_scope(
            request,
            organization=attempt.job.organization,
            workspace=getattr(attempt.job, "workspace", None),
        )
        return HarnessAttemptUser(attempt), attempt


class AgentFixEngineUser:
    is_authenticated = True
    is_agent_fix_engine = True

    def __init__(self, fix_run) -> None:
        self.fix_run = fix_run
        self.organization = fix_run.organization


class AgentFixEngineAuthentication(BaseAuthentication):
    """Authenticate the improvement engine's sandbox against its one fix run.

    Every refusal is a 401: a sandbox whose run ended, or whose credentials a relaunch
    rotated, has nothing left to do and exits.
    """

    def authenticate(self, request):
        from django.utils import timezone

        from simulate.models import AgentFixRun
        from simulate.services.hosted_harness import HostedHarnessError, hash_secret

        def refuse(code: str, message: str) -> HostedHarnessError:
            return HostedHarnessError(code, message, status_code=401)

        resolver_match = getattr(request, "resolver_match", None)
        fix_run_id = (getattr(resolver_match, "kwargs", None) or {}).get("pk")
        parts = get_authorization_header(request).split()
        if not fix_run_id or len(parts) != 2 or parts[0].lower() != b"bearer":
            raise refuse("authentication_required", "a fix run bearer is required")
        try:
            token = parts[1].decode("utf-8")
            fix_run = AgentFixRun.no_workspace_objects.select_related(
                "organization"
            ).get(id=fix_run_id)
        except (
            UnicodeDecodeError,
            ValidationError,
            ValueError,
            AgentFixRun.DoesNotExist,
        ) as exc:
            raise refuse(
                "authentication_invalid", "the fix run bearer is invalid"
            ) from exc
        if not fix_run.token_hash or not secrets.compare_digest(
            fix_run.token_hash, hash_secret(token)
        ):
            raise refuse("authentication_invalid", "the fix run bearer is invalid")
        if (
            fix_run.token_expires_at is None
            or timezone.now() >= fix_run.token_expires_at
        ):
            raise refuse("authentication_expired", "the fix run bearer has expired")
        _bind_runner_request_scope(
            request,
            organization=fix_run.organization,
            workspace=getattr(fix_run, "workspace", None),
        )
        return AgentFixEngineUser(fix_run), fix_run


class TrainerApiKeyAuthentication(APIKeyAuthentication):
    """An outside trainer's Open Reward Standard client, which sends one ``X-API-Key``.

    Its value is the organization key pair as ``<api key>:<secret key>``, or the API key alone
    with ``X-Secret-Key`` beside it. Either way it is the same key, with every refusal an API
    key gets; a browser session's bearer token is never accepted here. An ``rl_trainer`` key
    is accepted here and nowhere else; a person's key is accepted too, a dedicated MCP key
    is not.
    """

    accepts_rl_trainer_keys = True

    def _refuse_key_type(self, request, org_api_key):
        # A trainer route relays to the sandbox before its streamed answer exists, so a
        # dedicated MCP key is refused here, before the relay and before any read mark.
        if org_api_key.type == "mcp":
            raise PermissionDenied(
                "An MCP key cannot make this call", code="mcp_key_route_refused"
            )
        super()._refuse_key_type(request, org_api_key)

    def authenticate(self, request):
        supplied = request.headers.get("X-API-Key")
        if not supplied:
            parts = get_authorization_header(request).split()
            if len(parts) == 2 and parts[0].lower() == b"bearer":
                try:
                    token = parts[1].decode("utf-8")
                except UnicodeDecodeError:
                    return None
                if ":" in token:
                    supplied = token
        if not supplied:
            return None
        api_key, _, secret_key = supplied.partition(":")
        secret_key = secret_key or request.headers.get("X-Secret-Key", "")
        if not api_key or not secret_key:
            raise AuthenticationFailed(
                "X-API-Key must be <api key>:<secret key>", code="api_key_malformed"
            )
        return self._authenticate_key_pair(request, api_key, secret_key)


class HarnessConversationUser:
    is_authenticated = True
    is_harness_conversation = True

    def __init__(self, conversation) -> None:
        self.conversation = conversation
        self.organization = conversation.organization


class HarnessConversationAuthentication(BaseAuthentication):
    """Authenticate the outbound guest holding one conversation lease."""

    def authenticate(self, request):
        from django.utils import timezone

        from simulate.models import HostedHarnessConversationLease
        from simulate.services.hosted_harness import HostedHarnessError, hash_secret

        resolver_match = getattr(request, "resolver_match", None)
        kwargs = getattr(resolver_match, "kwargs", {}) if resolver_match else {}
        conversation_id = kwargs.get("pk") or kwargs.get("conversation_id")
        if not conversation_id:
            raise HostedHarnessError(
                "conversation_mismatch",
                "conversation id is missing from the request path",
                status_code=403,
            )
        parts = get_authorization_header(request).split()
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            raise HostedHarnessError(
                "authentication_required",
                "a harness conversation bearer is required",
                status_code=401,
            )
        try:
            supplied_token = parts[1].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise HostedHarnessError(
                "authentication_invalid",
                "conversation bearer is not valid UTF-8",
                status_code=401,
            ) from exc
        fence = request.headers.get("X-Harness-Conversation-Fence", "")
        try:
            lease = HostedHarnessConversationLease.no_workspace_objects.select_related(
                "conversation", "conversation__organization"
            ).get(conversation_id=conversation_id)
        except (
            ValidationError,
            ValueError,
            HostedHarnessConversationLease.DoesNotExist,
        ) as exc:
            raise HostedHarnessError(
                "conversation_lease_not_found",
                "conversation lease was not found",
                status_code=404,
            ) from exc
        if not secrets.compare_digest(lease.token_hash, hash_secret(supplied_token)):
            raise HostedHarnessError(
                "authentication_invalid",
                "conversation bearer is invalid",
                status_code=401,
            )
        if not fence or not secrets.compare_digest(
            lease.fence_hash, hash_secret(fence)
        ):
            raise HostedHarnessError(
                "conversation_fenced",
                "conversation fence is invalid",
                status_code=403,
            )
        if timezone.now() >= lease.expires_at:
            raise HostedHarnessError(
                "conversation_lease_expired",
                "conversation lease has expired",
                status_code=401,
            )
        if lease.state in {
            HostedHarnessConversationLease.State.EXPIRED,
            HostedHarnessConversationLease.State.RELEASED,
        }:
            raise HostedHarnessError(
                "conversation_lease_inactive",
                "conversation lease is no longer active",
                status_code=409,
            )
        conversation = lease.conversation
        _bind_runner_request_scope(
            request,
            organization=conversation.organization,
            workspace=getattr(conversation, "workspace", None),
        )
        return HarnessConversationUser(conversation), conversation


class _Target(NamedTuple):
    # The path kwarg holding the id the call acts on.
    kwarg: str
    # The HostedHarnessJob lookup from that id to a run; None when the id is the
    # environment itself.
    run_lookup: str | None


_ENVIRONMENT = _Target("pk", None)
_JOB = _Target("pk", "id")
_EXECUTION = _Target("test_execution_id", "test_execution_id")
_CALL = _Target("call_execution_id", "test_execution__calls__id")

# Every call a coding agent's key may make, by resolved view name and method, and
# what in its path ties it to an environment. Anything not listed is refused, so a
# new route stays closed to the key until it is added here. A ``None`` target
# names no environment in its path: the source upload only stores an archive, and
# the agent version made from it names the environment. An outside attempt's brief,
# submit and verdict name a run in the query or the multipart body, which is not
# parsed here, before the view's upload limit: AgentFixRunViewSet reads only the
# key's environment.
CODING_AGENT_ROUTES: dict[tuple[str, str], _Target | None] = {
    ("simulate:harness-job-source-upload", "POST"): None,
    ("simulate:harness-environment-detail", "GET"): _ENVIRONMENT,
    ("simulate:harness-environment-versions", "GET"): _ENVIRONMENT,
    ("simulate:harness-environment-create-agent-version", "POST"): _ENVIRONMENT,
    ("simulate:harness-environment-suite-members", "GET"): _ENVIRONMENT,
    ("simulate:harness-environment-suite-member-page", "GET"): _ENVIRONMENT,
    ("simulate:harness-environment-run-plan", "GET"): _ENVIRONMENT,
    ("simulate:harness-environment-run", "POST"): _ENVIRONMENT,
    ("simulate:harness-environment-verify", "POST"): _ENVIRONMENT,
    ("simulate:harness-environment-verify-detail", "GET"): _ENVIRONMENT,
    ("simulate:harness-job-detail", "GET"): _JOB,
    ("simulate:test-execution-detail", "GET"): _EXECUTION,
    ("simulate:v3-test-execution-calls", "GET"): _EXECUTION,
    ("simulate:v3-call-execution-detail", "GET"): _CALL,
    ("simulate:agent-fix-run-brief", "GET"): None,
    ("simulate:agent-fix-run-submit-attempt", "POST"): None,
    ("simulate:agent-fix-run-submit-changes", "POST"): None,
    ("simulate:agent-fix-run-verdict", "GET"): None,
}


class CodingAgentNeedsSuiteVersion(APIException):
    """No case can be held back from a coding agent whose environment has no suite
    version, or on an install with versioning off; its call is refused, so it is never
    served every case."""

    status_code = status.HTTP_409_CONFLICT
    default_code = "coding_agent_needs_suite_version"
    default_detail = (
        "A coding agent needs an environment with a scenario version and"
        " versioning on, so cases can be held back from it"
    )


def _can_hold_back(environment_id: UUID) -> bool:
    """Whether the environment has a suite version to hold cases back from."""
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_versioning.versions import versioning_enabled

    return (
        versioning_enabled()
        and HostedHarnessJob.no_workspace_objects.filter(
            id=environment_id, suite_version__isnull=False
        ).exists()
    )


def refuse_coding_agent_request(request, org_api_key: OrgApiKey) -> None:
    """Raise unless ``request`` is a call in ``CODING_AGENT_ROUTES`` that this coding
    agent key may make.

    Fails closed: a request with no resolved route is refused, and so is every call
    while the key's environment has nothing to hold back (409). Another environment
    is a 403. A run, execution or call id is a 404 unless it belongs to a user run
    of the key's environment that this key started, as ``coding_agent_key_id`` in
    the run's metadata records. A person's runs of the same environment can
    include cases the coding agent must not read, and a hidden run reads as one
    that does not exist.
    """
    environment_id = org_api_key.simulation_environment_id
    match = getattr(request, "resolver_match", None)
    route = (getattr(match, "view_name", None), getattr(request, "method", None))
    if route not in CODING_AGENT_ROUTES or environment_id is None:
        raise PermissionDenied(
            "A coding agent key cannot make this call",
            code="coding_agent_route_refused",
        )
    if not _can_hold_back(environment_id):
        raise CodingAgentNeedsSuiteVersion()
    target = CODING_AGENT_ROUTES[route]
    if target is None:
        return
    try:
        target_id = UUID(str(match.kwargs[target.kwarg]))
    except (KeyError, ValueError):
        target_id = None
    if target.run_lookup is None:
        if target_id != environment_id:
            raise PermissionDenied(
                "A coding agent key acts on its own environment only",
                code="coding_agent_environment_refused",
            )
        return

    from simulate.models import HostedHarnessJob
    from simulate.selectors.runs import user_runs

    if (
        target_id is None
        or not HostedHarnessJob.no_workspace_objects.filter(
            user_runs(),
            environment_id=environment_id,
            payload__metadata__coding_agent_key_id=str(org_api_key.id),
            **{target.run_lookup: target_id},
        ).exists()
    ):
        raise NotFound()


def bindable_environment(request, environment_id: UUID) -> HostedHarnessJob | None:
    """The environment, if the caller of ``request`` can see it, that a coding agent
    key they mint may be bound to; same tenancy as the environment routes. One it
    could hold nothing back on is refused (409), as every call of the key would be."""
    from simulate.models import HostedHarnessJob
    from simulate.services.harness_provider import request_organization, scope_jobs

    environment = scope_jobs(
        HostedHarnessJob.no_workspace_objects.filter(
            id=environment_id,
            organization=request_organization(request),
            environment__isnull=True,
        ),
        request,
    ).first()
    if environment is not None and not _can_hold_back(environment.id):
        raise CodingAgentNeedsSuiteVersion()
    return environment
